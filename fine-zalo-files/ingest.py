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
from unpack import unpack_zip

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
    new_blobs = list(state.get("newBlobs", []))
    source_path = job / request.get("source", "source.bin")
    work = job / "work"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    is_zip = ext_of(request["fileName"]) == "zip"

    def save_state(**changes):
        state.update(changes)
        state.update(done=len(manifest), newBlobs=new_blobs)
        write_json(job / "state.json", state)

    def fail(message):
        originals.drop_new(owner, new_blobs)
        shutil.rmtree(work, ignore_errors=True)
        source_path.unlink(missing_ok=True)
        new_blobs.clear()
        save_state(state="failed", error=message)

    def row_for(index, name, path, member_error, size, sha256):
        """Xử lý một tệp: đọc chữ trước, rồi cất bản gốc. Ném Classified nếu có dấu MẬT."""
        fid = file_id(sha256, index)
        if member_error:
            return {"fileId": fid, "path": name, "name": PurePosixPath(name).name, "size": 0, "sha256": "",
                    "mime": "", "stored": False, "storeNote": None, "textState": "error",
                    "error": member_error, "parts": 0}
        base = PurePosixPath(name).name
        member_work = work / f"w{index}"
        member_work.mkdir()
        try:
            text_state, text, error = read_text(base, path, member_work)
        finally:
            shutil.rmtree(member_work, ignore_errors=True)
        mime = mime_of(base)
        result = originals.put(owner, path, sha256, base, mime)
        if not result["stored"]:
            Path(path).unlink(missing_ok=True)
        elif result["new_blob"]:
            new_blobs.append(sha256)
        parts = write_parts(job, fid, text) if text_state == "ok" else 0
        return {"fileId": fid, "path": name, "name": base, "size": size, "sha256": sha256, "mime": mime,
                "stored": bool(result["stored"]), "storeNote": result["reason"], "textState": text_state,
                "error": error, "parts": parts}

    try:
        if is_zip:
            if not source_path.exists():
                members = []
            else:
                members = unpack_zip(source_path, work / "members")
            total = len(members)
        else:
            total = 1
        save_state(state="running", total=total, error=None)

        if is_zip:
            for index, member in enumerate(members):
                if index < len(manifest):
                    continue
                manifest.append(row_for(index, member.path, member.file, member.error, member.size, member.sha256))
                write_json(job / "manifest.json", manifest)
                save_state()
            source_sha = request.get("sha256") or ""
            if source_path.exists():
                source_sha = sha256_file(source_path)
                result = originals.put(owner, source_path, source_sha, request["fileName"], "application/zip")
                if not result["stored"]:
                    source_path.unlink(missing_ok=True)
                elif result["new_blob"]:
                    new_blobs.append(source_sha)
                source = {"sha256": source_sha, "stored": bool(result["stored"]), "storeNote": result["reason"]}
            else:
                source = state.get("source") or {"sha256": source_sha, "stored": bool(originals.path(owner, source_sha)), "storeNote": None}
        else:
            if not manifest:
                if not source_path.exists():
                    raise FileError("Thiếu tệp nguồn của tác vụ.")
                sha = sha256_file(source_path)
                size = source_path.stat().st_size
                manifest.append(row_for(0, request["fileName"], source_path, None, size, sha))
                write_json(job / "manifest.json", manifest)
            first = manifest[0]
            source = {"sha256": first["sha256"], "stored": first["stored"], "storeNote": first["storeNote"]}
        shutil.rmtree(work, ignore_errors=True)
        save_state(state="done", error=None, source=source)
    except Classified:
        fail(CLASSIFIED_ERROR)
    except FileError as error:
        fail(str(error))


def main():
    key = sys.argv[1]
    secret = os.environ["ORIGINALS_SECRET"].encode()
    store = Originals(os.environ.get("ORIGINALS_ROOT", "/originals"), secret,
                      int(os.environ.get("ORIGINALS_QUOTA_PER_OWNER", 5368709120)),
                      int(os.environ.get("ORIGINALS_MIN_FREE", 5368709120)))
    run_job(Path(os.environ.get("ORIGINALS_ROOT", "/originals")), key, store)


if __name__ == "__main__":
    main()
