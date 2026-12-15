"""Tác vụ ingest chạy trong worker không mạng: giải nén, cất bản gốc theo SHA-256, đọc chữ.

Thư mục tác vụ <root>/jobs/<jobKey>/: request.json (gateway ghi), state.json, manifest.json,
text/<fileId>.<n>.txt. run_job chạy lại được: dòng đã có trong manifest.json được bỏ qua.
"""
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path, PurePosixPath

import processor
from originals import Originals
from processor import FileError, MEDIA, MIME, ext_of
from unpack import ARCHIVE_MIME, archive_kind, unpack_archive

PART_CHARS = 500000
MEMBER_SECONDS = 110
CLASSIFIED_ERROR = "Tài liệu có dấu MẬT bị chặn; không lưu tệp nào trong gói."
EMPTY_TEXT = "File không có văn bản đọc được."


def write_json(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def mime_of(name):
    kind = archive_kind(name)
    if kind:
        return ARCHIVE_MIME[kind]
    ext = ext_of(name)
    if ext in MIME:
        return MIME[ext]
    if ext in MEDIA:
        return MEDIA[ext][1]
    return "application/octet-stream"


def file_id(sha256, index):
    return (sha256[:16] or "0" * 16) + "-" + str(index)


def write_parts(job, fid, text):
    folder = job / "text"
    folder.mkdir(exist_ok=True)
    chunks = [text[i:i + PART_CHARS] for i in range(0, len(text), PART_CHARS)]
    for number, chunk in enumerate(chunks, 1):
        write_json_text(folder / f"{fid}.{number}.txt", chunk)
    return len(chunks)


def write_json_text(path, text):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class Classified(Exception):
    pass


def read_text(name, path, work):
    """(textState, text, error). Ném Classified khi gặp dấu MẬT."""
    try:
        text = processor.extract_path(name, path, work, time.monotonic() + MEMBER_SECONDS)
    except FileError as error:
        message = str(error)
        if "dấu MẬT" in message:
            raise Classified() from None
        if message == EMPTY_TEXT:
            return "empty", "", None
        return "error", "", message
    except Exception:
        return "error", "", "Chưa đọc được tệp này."
    if processor.classified(text):
        raise Classified()
    return ("ok", text, None) if text.strip() else ("empty", "", None)


def abort_job(root, job_key, originals, message):
    """Hủy tác vụ: trả lại mọi tham chiếu mà tác vụ này đã thêm (mỗi lần put thành công một mục) rồi đặt failed."""
    job = Path(root) / "jobs" / job_key
    state = read_json(job / "state.json", {})
    request = read_json(job / "request.json", {})
    owner = request.get("fineOwner")
    refs = list(state.get("putRefs", []))
    pending = state.get("pending")
    if owner and pending and not pending.get("put"):
        now = originals.refs(owner, pending["sha"])
        if now is not None and now > pending["before"]:
            refs.append(pending["sha"])
    if owner and refs:
        originals.drop_new(owner, refs)
    shutil.rmtree(job / "work", ignore_errors=True)
    (job / request.get("source", "source.bin")).unlink(missing_ok=True)
    state.update(state="failed", error=message, putRefs=[], pending=None)
    write_json(job / "state.json", state)


def run_job(root, job_key, originals):
    root = Path(root)
    job = root / "jobs" / job_key
    request = read_json(job / "request.json", None)
    if not request:
        raise FileError("Thiếu request.json của tác vụ.")
    state = read_json(job / "state.json", {})
    if state.get("state") in ("done", "failed"):
        return
    owner = request["fineOwner"]
    manifest = read_json(job / "manifest.json", [])
    put_refs = list(state.get("putRefs", []))
    source_path = job / request.get("source", "source.bin")
    work = job / "work"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    # Gói (ZIP, RAR, 7z, TAR, TAR.GZ) được giải thành các tệp con.
    # "không giải nén" (request unzip false): gói được cất nguyên như một tệp, chỉ dò dấu MẬT, không lấy chữ.
    kind = archive_kind(request["fileName"])
    keep_zip = bool(kind) and request.get("unzip", True) is False
    is_zip = bool(kind) and not keep_zip

    def save_state(**changes):
        state.update(changes)
        state.update(done=len(manifest), putRefs=put_refs)
        write_json(job / "state.json", state)

    def do_put(key, sha256, src, name, mime):
        """put có ghi nhận trước/sau để chạy lại không cộng tham chiếu hai lần."""
        pending = state.get("pending")
        if pending and pending.get("key") == key and pending.get("sha") == sha256:
            if pending.get("put"):
                result = pending["result"]
                if not result["stored"]:
                    Path(src).unlink(missing_ok=True)
                return result
            now = originals.refs(owner, sha256)
            if now is not None and now > pending["before"]:
                put_refs.append(sha256)
                result = {"stored": True, "new_blob": False, "reason": None}
                save_state(pending={**pending, "put": True, "result": result})
                return result
        before = originals.refs(owner, sha256)
        save_state(pending={"key": key, "sha": sha256, "before": -1 if before is None else before, "put": False})
        result = originals.put(owner, src, sha256, name, mime)
        if result["stored"]:
            put_refs.append(sha256)
        else:
            Path(src).unlink(missing_ok=True)
        save_state(pending={"key": key, "sha": sha256, "before": -1 if before is None else before,
                            "put": True, "result": result})
        return result

    def scan_kept_zip():
        """Gói giữ nguyên vẫn bị chặn nếu tệp con có dấu MẬT: đọc từng tệp con rồi bỏ chữ.
        Gói không mở được (vượt giới hạn, hỏng, có mật khẩu) thì như tệp không đọc được: vẫn cất bản gốc."""
        try:
            members = unpack_archive(source_path, work / "scan", kind)
        except FileError:
            return
        try:
            for index, member in enumerate(members):
                if member.error or not member.file:
                    continue
                member_work = work / f"s{index}"
                member_work.mkdir()
                try:
                    read_text(PurePosixPath(member.path).name, member.file, member_work)
                finally:
                    shutil.rmtree(member_work, ignore_errors=True)
                    Path(member.file).unlink(missing_ok=True)
        finally:
            shutil.rmtree(work / "scan", ignore_errors=True)

    def finish_row(row):
        manifest.append(row)
        write_json(job / "manifest.json", manifest)
        save_state(pending=None)

    def row_for(index, name, path, member_error, size, sha256):
        """Đọc chữ trước, rồi cất bản gốc. Ném Classified nếu có dấu MẬT."""
        fid = file_id(sha256, index)
        base = PurePosixPath(name).name
        if member_error:
            return {"fileId": fid, "path": name, "name": base, "size": 0, "sha256": "",
                    "mime": "", "stored": False, "storeNote": None, "textState": "error",
                    "error": member_error, "parts": 0}
        readable = Path(path) if path and Path(path).exists() else originals.path(owner, sha256)
        member_work = work / f"w{index}"
        member_work.mkdir()
        try:
            if keep_zip:
                text_state, text, error = "empty", "", None  # chỉ giữ bản gốc ZIP (đã dò MẬT), không có chữ
            elif readable is None:
                text_state, text, error = "error", "", "Chưa đọc được tệp này."
            else:
                text_state, text, error = read_text(base, readable, member_work)
        finally:
            shutil.rmtree(member_work, ignore_errors=True)
        mime = mime_of(base)
        result = do_put(index, sha256, path, base, mime)
        parts = write_parts(job, fid, text) if text_state == "ok" else 0
        return {"fileId": fid, "path": name, "name": base, "size": size, "sha256": sha256, "mime": mime,
                "stored": bool(result["stored"]), "storeNote": result["reason"], "textState": text_state,
                "error": error, "parts": parts}

    try:
        members = []
        if is_zip:
            if source_path.exists():
                members = unpack_archive(source_path, work / "members", kind)
                total = len(members)
            else:
                total = state.get("total", len(manifest))
        else:
            total = 1
        save_state(state="running", total=total, error=None)

        if is_zip:
            for index, member in enumerate(members):
                if index < len(manifest):
                    continue
                finish_row(row_for(index, member.path, member.file, member.error, member.size, member.sha256))
            if source_path.exists():
                source_sha = sha256_file(source_path)
                result = do_put("source", source_sha, source_path, request["fileName"], ARCHIVE_MIME[kind])
                source = {"sha256": source_sha, "stored": bool(result["stored"]), "storeNote": result["reason"]}
                save_state(pending=None)
            else:
                source = state.get("source")
                if not source:
                    pending = state.get("pending") or {}
                    sha = pending.get("sha") or request.get("sha256") or ""
                    result = pending.get("result") or {"stored": originals.path(owner, sha) is not None, "reason": None}
                    if pending and not pending.get("put") and (originals.refs(owner, sha) or -1) > pending["before"]:
                        put_refs.append(sha)
                    source = {"sha256": sha, "stored": bool(result["stored"]), "storeNote": result.get("reason")}
        else:
            if not manifest:
                pending = state.get("pending") or {}
                if source_path.exists():
                    sha = sha256_file(source_path)
                    size = source_path.stat().st_size
                elif pending.get("sha"):
                    sha = pending["sha"]
                    stored = originals.path(owner, sha)
                    if stored is None:
                        raise FileError("Thiếu tệp nguồn của tác vụ.")
                    size = stored.stat().st_size
                else:
                    raise FileError("Thiếu tệp nguồn của tác vụ.")
                if keep_zip and source_path.exists():
                    scan_kept_zip()
                finish_row(row_for(0, request["fileName"], source_path, None, size, sha))
            first = manifest[0]
            source = {"sha256": first["sha256"], "stored": first["stored"], "storeNote": first["storeNote"]}
        shutil.rmtree(work, ignore_errors=True)
        save_state(state="done", error=None, source=source, pending=None)
    except Classified:
        abort_job(root, job_key, originals, CLASSIFIED_ERROR)
    except FileError as error:
        abort_job(root, job_key, originals, str(error))


def main():
    key = sys.argv[1]
    secret = os.environ["ORIGINALS_SECRET"].encode()
    store = Originals(os.environ.get("ORIGINALS_ROOT", "/originals"), secret,
                      int(os.environ.get("ORIGINALS_QUOTA_PER_OWNER", 5368709120)),
                      int(os.environ.get("ORIGINALS_MIN_FREE", 5368709120)))
    run_job(Path(os.environ.get("ORIGINALS_ROOT", "/originals")), key, store)


if __name__ == "__main__":
    main()
