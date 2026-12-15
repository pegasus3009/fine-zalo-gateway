"""Giải nén ZIP ra đĩa theo luồng, có kiểm tra an toàn (zip-slip, liên kết, mã hóa, tỷ lệ nén, tổng dung lượng).

Mỗi tệp được ghi vào dest/<số thứ tự>, không dùng tên trong ZIP làm đường dẫn đĩa.
ZIP lồng nhau được giải thành các Member với path dạng "con.zip/a.pdf"; chính tệp con.zip
không được trả về như một Member (chỉ nội dung của nó).
"""
import hashlib
import stat
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Optional

from processor import BLOCKED, MEDIA, MIME, FileError, ext_of, name_ok

CHUNK = 1024 * 1024


@dataclass
class Member:
    path: str
    file: Optional[Path]
    size: int
    sha256: str
    error: Optional[str] = None


def decode_name(entry):
    """Tên tệp đúng dấu: cờ UTF-8 bật thì zipfile đã giải mã UTF-8; tắt thì thử cp437 -> utf-8, lỗi thì giữ cp437."""
    name = entry.orig_filename
    if not entry.flag_bits & 0x800:
        try:
            name = name.encode("cp437").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return unicodedata.normalize("NFC", name)


class _State:
    def __init__(self, dest, max_total, max_files, max_ratio):
        self.dest, self.max_total, self.max_files, self.max_ratio = dest, max_total, max_files, max_ratio
        self.total, self.files, self.index = 0, 0, 0
        self.written = []


def _check_name(name, parts_seen, prefix):
    parts = name.split("/")
    if not name or name.startswith("/") or "\\" in name or ":" in name or "\x00" in name or any(p in ("..", ".") for p in parts):
        raise FileError("ZIP có đường dẫn hoặc liên kết không an toàn.")
    key = (prefix + name.rstrip("/")).casefold()
    if key in parts_seen:
        raise FileError("ZIP có tên file trùng nhau.")
    parts_seen.add(key)


def _extract(archive, entry, state, target=None, count_total=True):
    """Ghi một tệp ra đĩa theo khối, đếm byte thật. Trả (file, size, sha256)."""
    if target is None:
        state.index += 1
        target = state.dest / str(state.index)
    state.written.append(target)
    digest, size = hashlib.sha256(), 0
    with archive.open(entry) as src, open(target, "wb") as out:
        while True:
            block = src.read(CHUNK)
            if not block:
                break
            size += len(block)
            state.total += len(block)
            if size > entry.file_size or state.total > state.max_total:
                raise FileError(f"ZIP vượt dung lượng giải nén tối đa {state.max_total // 1048576} MB hoặc khai báo sai dung lượng.")
            if size > max(1, entry.compress_size) * state.max_ratio:
                raise FileError(f"ZIP vượt tỷ lệ nén tối đa {state.max_ratio} lần.")
            digest.update(block)
            out.write(block)
    if size != entry.file_size:
        raise FileError("ZIP khai báo sai dung lượng hoặc đọc thiếu file.")
    if not count_total:
        state.total -= size  # ZIP con chỉ là trung gian, không tính hai lần
    return target, size, digest.hexdigest()


def _walk(source, prefix, depth, state, nested_depth, members):
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile:
        raise FileError("ZIP không hợp lệ hoặc dữ liệu bị hỏng.") from None
    with archive:
        entries = archive.infolist()
        files = [e for e in entries if not e.is_dir()]
        if state.files + len(files) > state.max_files:
            raise FileError(f"ZIP có {state.files + len(files)} tệp, vượt giới hạn {state.max_files} tệp; anh/chị chia thành nhiều ZIP nhỏ hơn giúp em.")
        state.files += len(files)
        seen = set()
        # Kiểm tra cả gói trước khi ghi bất kỳ byte nào.
        names = {}
        for entry in entries:
            if stat.S_ISLNK(entry.external_attr >> 16):
                raise FileError("ZIP có đường dẫn hoặc liên kết không an toàn.")
            if entry.flag_bits & 1:
                raise FileError("ZIP có mật khẩu, anh/chị gửi bản không mật khẩu giúp em.")
            if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise FileError("ZIP dùng phương pháp nén không được hỗ trợ.")
            name = decode_name(entry)
            _check_name(name, seen, "")
            names[entry.filename] = name
            if entry.is_dir():
                continue
            if entry.file_size > max(1, entry.compress_size) * state.max_ratio:
                raise FileError(f"ZIP vượt tỷ lệ nén tối đa {state.max_ratio} lần.")
        if sum(e.file_size for e in files) + state.total > state.max_total:
            raise FileError(f"ZIP vượt dung lượng giải nén tối đa {state.max_total // 1048576} MB.")
        for entry in entries:
            if entry.is_dir():
                continue
            name = names[entry.filename]
            full = prefix + name
            base = PurePosixPath(name).name
            try:
                name_ok(base)
            except FileError:
                members.append(Member(full, None, 0, "", "Tên tệp không an toàn."))
                continue
            ext = ext_of(base)
            if ext in BLOCKED:
                members.append(Member(full, None, 0, "", f"Tệp chạy được ({ext}); không nhận."))
                continue
            if ext == "zip":
                if depth >= nested_depth:
                    raise FileError("ZIP lồng nhau quá 1 tầng; anh/chị gửi lại ZIP không lồng giúp em.")
                state.index += 1
                tmp = state.dest / f"nested-{state.index}"
                _extract(archive, entry, state, tmp, count_total=False)
                try:
                    _walk(tmp, full + "/", depth + 1, state, nested_depth, members)
                finally:
                    tmp.unlink(missing_ok=True)
                continue
            if ext and ext not in MIME and ext not in MEDIA:
                members.append(Member(full, None, 0, "", f"Loại tệp .{ext} không được hỗ trợ."))
                continue
            if entry.file_size == 0:
                members.append(Member(full, None, 0, "", "Tệp rỗng."))
                continue
            file, size, digest = _extract(archive, entry, state)
            members.append(Member(full, file, size, digest))


def unpack_zip(src, dest, max_total=314572800, max_files=500, max_ratio=100, nested_depth=1):
    """Giải nén src vào dest, trả list[Member]. Lỗi cả gói raise FileError và dọn tệp đã ghi."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    state = _State(dest, max_total, max_files, max_ratio)
    members = []
    try:
        _walk(Path(src), "", 0, state, nested_depth, members)
    except FileError:
        _cleanup(state)
        raise
    except Exception:
        _cleanup(state)
        raise FileError("ZIP không hợp lệ hoặc dữ liệu bị hỏng.") from None
    return members


def _cleanup(state):
    for path in state.written:
        path.unlink(missing_ok=True)
