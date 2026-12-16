"""Giải nén ZIP, RAR (RAR4, RAR5), 7z, TAR, TAR.GZ ra đĩa theo luồng, có kiểm tra an toàn
(zip-slip, liên kết, thiết bị, mã hóa, tỷ lệ nén, tổng dung lượng, số tệp).

Mỗi tệp được ghi vào dest/<số thứ tự>, không dùng tên trong gói làm đường dẫn đĩa.
Gói lồng nhau (zip/rar/7z/tar trong gói) được giải 1 tầng thành các Member với path dạng
"con.rar/a.pdf"; chính tệp gói con không được trả về như một Member (chỉ nội dung của nó).
ZIP đọc bằng zipfile như trước; RAR/7z/TAR đọc bằng libarchive (gói libarchive13) qua ctypes,
chỉ bật đúng định dạng nhận ra theo byte đầu (không bật "all": định dạng mtree đọc được tệp trên đĩa).
"""
import ctypes
import ctypes.util
import hashlib
import os
import stat
import sys
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Optional

from processor import BLOCKED, MEDIA, MIME, FileError, ext_of, name_ok

CHUNK = 1024 * 1024
BAD_ARCHIVE = "Không giải nén được tệp nén này; nếu tệp có mật khẩu, anh/chị gửi bản không mật khẩu giúp em."
ENCRYPTED_ARCHIVE = "Tệp nén có mật khẩu, anh/chị gửi bản không mật khẩu giúp em."
NO_LIBARCHIVE = "Máy chủ chưa hỗ trợ giải nén loại tệp này."
BAD_ZIP = "ZIP không hợp lệ hoặc dữ liệu bị hỏng."
ARCHIVE_MIME = {"zip": "application/zip", "rar": "application/vnd.rar", "7z": "application/x-7z-compressed",
                "tar": "application/x-tar", "tgz": "application/gzip"}


def archive_kind(name):
    """Loại gói theo tên: "zip", "rar", "7z", "tar", "tgz" (.tar.gz/.tgz) hoặc None. Tệp .gz lẻ không phải gói."""
    low = (name or "").lower()
    if low.endswith((".tar.gz", ".tgz")):
        return "tgz"
    ext = ext_of(low)
    return ext if ext in ("zip", "rar", "7z", "tar") else None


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


def _check_name(name, parts_seen, prefix, label="ZIP"):
    parts = name.split("/")
    if not name or name.startswith("/") or "\\" in name or ":" in name or "\x00" in name or any(p in ("..", ".") for p in parts):
        raise FileError(f"{label} có đường dẫn hoặc liên kết không an toàn.")
    key = (prefix + name.rstrip("/")).casefold()
    if key in parts_seen:
        raise FileError(f"{label} có tên file trùng nhau.")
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


def _walk_zip(source, prefix, depth, state, nested_depth, members):
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile:
        raise FileError(BAD_ZIP) from None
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
            kind = archive_kind(base)
            if kind:
                if depth >= nested_depth:
                    raise FileError("ZIP lồng nhau quá 1 tầng; anh/chị gửi lại ZIP không lồng giúp em.")
                state.index += 1
                tmp = state.dest / f"nested-{state.index}"
                _extract(archive, entry, state, tmp, count_total=False)
                try:
                    _walk(tmp, kind, full + "/", depth + 1, state, nested_depth, members)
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


def _walk(source, kind, prefix, depth, state, nested_depth, members):
    """ZIP khai báo theo tên đi thẳng zipfile như trước; loại khác nhận diện theo byte đầu."""
    if kind == "zip":
        return _walk_zip(source, prefix, depth, state, nested_depth, members)
    with open(source, "rb") as handle:
        head = handle.read(512)
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):  # gói đặt tên .rar/.7z nhưng thật ra là ZIP
        return _walk_zip(source, prefix, depth, state, nested_depth, members)
    plan = _sniff(head)
    if plan is None:
        raise FileError(BAD_ARCHIVE)
    _walk_libarchive(source, plan, prefix, depth, state, nested_depth, members)


def _sniff(head):
    """(định dạng libarchive, bộ lọc) theo byte đầu; None nếu không phải RAR/7z/TAR/TAR.GZ."""
    if head.startswith(b"Rar!\x1a\x07\x01\x00"):
        return "rar5", "none"
    if head.startswith(b"Rar!\x1a\x07\x00"):
        return "rar", "none"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7zip", "none"
    if head.startswith(b"\x1f\x8b"):
        return "tar", "gzip"
    if head[257:262] == b"ustar":
        return "tar", "none"
    return None


ARCHIVE_EOF, ARCHIVE_OK, ARCHIVE_WARN = 1, 0, -20
_LIB = None
RAR5_SIGNATURE = b"Rar!\x1a\x07\x01\x00"


def _vint(buf, pos):
    """Số nguyên RAR5 (7 bit mỗi byte, bit cao = còn tiếp), tối đa 10 byte. Trả (giá trị, vị trí sau)."""
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(buf):
            raise ValueError("vint")
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
    raise ValueError("vint")


def _rar5_encrypted(path):
    """True nếu tiêu đề RAR5 cho thấy mật khẩu: khối mã hóa tiêu đề (loại 4, -hp) hoặc bản ghi phụ loại 0x01
    trong tiêu đề tệp/dịch vụ (-p, mặc định của WinRAR). libarchive 3.6/3.7 bỏ qua bản ghi này nên không báo
    mã hóa. Chỉ đọc tiêu đề, nhảy qua dữ liệu. Tiêu đề hỏng: False, để libarchive tự báo lỗi."""
    try:
        with open(path, "rb") as handle:
            if handle.read(8) != RAR5_SIGNATURE:
                return False
            while True:
                head = handle.read(7)  # CRC32 (4 byte) + cỡ tiêu đề (vint, tối đa 3 byte)
                if len(head) < 5:
                    return False
                size, pos = _vint(head, 4)
                if size <= 0 or size > 2 * 1024 * 1024 or pos > 7:
                    return False
                handle.seek(pos - len(head), os.SEEK_CUR)
                data = handle.read(size)
                if len(data) < size:
                    return False
                htype, at = _vint(data, 0)
                flags, at = _vint(data, at)
                extra = data_size = 0
                if flags & 0x01:
                    extra, at = _vint(data, at)
                if flags & 0x02:
                    data_size, at = _vint(data, at)
                if htype == 4:
                    return True  # mã hóa cả tiêu đề
                if htype == 5:
                    return False  # hết gói
                if htype in (2, 3) and 0 < extra <= size:
                    area, at = data[size - extra:], 0
                    while at < len(area):
                        record, body = _vint(area, at)
                        if record == 0:
                            break
                        if _vint(area, body)[0] == 0x01:
                            return True
                        at = body + record
                handle.seek(data_size, os.SEEK_CUR)
    except (OSError, ValueError):
        return False


class _Lib:
    """Khai báo ctypes tối thiểu cho libarchive.so.13 (Debian bookworm 3.6.2): không phụ thuộc phiên bản libarchive-c."""

    def __init__(self):
        path = os.environ.get("LIBARCHIVE") or ctypes.util.find_library("archive") or "libarchive.so.13"
        lib = ctypes.CDLL(path)
        P, I, S = ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p

        def fn(name, args, res):
            f = getattr(lib, "archive_" + name)
            f.argtypes, f.restype = args, res
            return f
        self.read_new = fn("read_new", [], P)
        self.read_free = fn("read_free", [P], I)
        self.formats = {n: fn("read_support_format_" + n, [P], I) for n in ("rar", "rar5", "7zip", "tar")}
        self.filters = {n: fn("read_support_filter_" + n, [P], I) for n in ("none", "gzip")}
        self.open = fn("read_open_filename", [P, S, ctypes.c_size_t], I)
        self.next_header = fn("read_next_header2", [P, P], I)
        self.read_data = fn("read_data", [P, P, ctypes.c_size_t], ctypes.c_ssize_t)
        self.error_string = fn("error_string", [P], S)
        self.entry_new = fn("entry_new", [], P)
        self.entry_free = fn("entry_free", [P], None)
        self.pathname_utf8 = fn("entry_pathname_utf8", [P], S)
        self.pathname = fn("entry_pathname", [P], S)
        self.size = fn("entry_size", [P], ctypes.c_int64)
        self.size_is_set = fn("entry_size_is_set", [P], I)
        self.filetype = fn("entry_filetype", [P], ctypes.c_uint)
        self.hardlink = fn("entry_hardlink", [P], S)
        self.symlink = fn("entry_symlink", [P], S)
        self.is_encrypted = fn("entry_is_encrypted", [P], I)


def _lib():
    global _LIB
    if _LIB is None:
        try:
            _LIB = _Lib()
        except (OSError, AttributeError) as error:
            # Lỗi cài đặt máy chủ, không phải tệp hỏng hay có mật khẩu: ghi rõ cho người vận hành.
            print(f"[unpack] không nạp được libarchive13 (cần cho RAR/7z/TAR): {error}", file=sys.stderr, flush=True)
            raise FileError(NO_LIBARCHIVE) from None
    return _LIB


class _Reader:
    """Một lượt đọc tuần tự qua gói bằng libarchive; mọi lỗi của thư viện thành FileError."""

    def __init__(self, source, plan):
        self.lib = lib = _lib()
        self.archive = self.entry = None
        try:
            self.archive = lib.read_new()
            self.entry = lib.entry_new()
            if not self.archive or not self.entry:
                raise FileError(BAD_ARCHIVE)
            fmt, flt = plan
            self._check(lib.filters[flt](self.archive))
            self._check(lib.formats[fmt](self.archive))
            self._check(lib.open(self.archive, os.fsencode(str(source)), 65536))
        except BaseException:
            self.close()
            raise

    def _fail(self):
        message = (self.lib.error_string(self.archive) or b"").decode("utf-8", "replace").lower()
        if "encrypt" in message or "passphrase" in message or "password" in message:
            raise FileError(ENCRYPTED_ARCHIVE)
        raise FileError(BAD_ARCHIVE)

    def _check(self, code):
        if code < ARCHIVE_WARN:
            self._fail()
        return code

    def entries(self):
        """Lặp (name, size hoặc None, loại) cho từng mục; loại: "dir", "file" hoặc "unsafe"."""
        lib = self.lib
        while True:
            code = lib.next_header(self.archive, self.entry)
            if code == ARCHIVE_EOF:
                return
            if code not in (ARCHIVE_OK, ARCHIVE_WARN):  # cả ARCHIVE_RETRY: không đoán, coi là hỏng
                self._fail()
            if lib.is_encrypted(self.entry) > 0:
                raise FileError(ENCRYPTED_ARCHIVE)
            raw = lib.pathname_utf8(self.entry)
            if raw is not None:
                name = raw.decode("utf-8", "replace")
            else:
                raw = lib.pathname(self.entry) or b""
                try:
                    name = raw.decode("utf-8")
                except UnicodeDecodeError:
                    name = raw.decode("cp437")
            name = unicodedata.normalize("NFC", name)
            while name.startswith("./") and len(name) > 2:
                name = name[2:]  # tar tạo bằng "tar czf x.tgz ." có tiền tố "./" vô hại
            ftype = lib.filetype(self.entry) & 0o170000
            if lib.hardlink(self.entry) is not None or lib.symlink(self.entry) is not None or ftype not in (stat.S_IFREG, stat.S_IFDIR):
                kind = "unsafe"  # liên kết mềm/cứng, thiết bị, FIFO, socket
            else:
                kind = "dir" if ftype == stat.S_IFDIR else "file"
            size = lib.size(self.entry) if lib.size_is_set(self.entry) else None
            if size is not None and size < 0:
                raise FileError(BAD_ARCHIVE)
            yield name, size, kind

    def blocks(self):
        buf = ctypes.create_string_buffer(CHUNK)
        while True:
            n = self.lib.read_data(self.archive, buf, CHUNK)
            if n < 0:
                self._fail()  # kể cả ARCHIVE_WARN khi đọc dữ liệu: coi là hỏng
            if n == 0:
                return
            yield ctypes.string_at(buf, n)

    def close(self):
        if getattr(self, "entry", None):
            self.lib.entry_free(self.entry)
            self.entry = None
        if getattr(self, "archive", None):
            self.lib.read_free(self.archive)
            self.archive = None


def _extract_stream(reader, size, state, limit, used, target=None, count_total=True):
    """Ghi dữ liệu mục hiện tại ra đĩa theo khối. used: [byte đã giải của gói này] để chặn tỷ lệ nén."""
    if target is None:
        state.index += 1
        target = state.dest / str(state.index)
    state.written.append(target)
    digest, written = hashlib.sha256(), 0
    with open(target, "wb") as out:
        for block in reader.blocks():
            written += len(block)
            used[0] += len(block)
            state.total += len(block)
            if (size is not None and written > size) or state.total > state.max_total:
                raise FileError(f"Tệp nén vượt dung lượng giải nén tối đa {state.max_total // 1048576} MB hoặc khai báo sai dung lượng.")
            if used[0] > limit:
                raise FileError(f"Tệp nén vượt tỷ lệ nén tối đa {state.max_ratio} lần.")
            digest.update(block)
            out.write(block)
    if size is not None and written != size:
        raise FileError("Tệp nén khai báo sai dung lượng hoặc đọc thiếu file.")
    if not count_total:
        state.total -= written  # gói con chỉ là trung gian, không tính hai lần
    return target, written, digest.hexdigest()


def _walk_libarchive(source, plan, prefix, depth, state, nested_depth, members):
    """Như _walk_zip: lượt 1 chỉ đọc tiêu đề và kiểm tra cả gói, lượt 2 mới ghi tệp ra đĩa."""
    label = "Tệp nén"
    if plan[0] == "rar5" and _rar5_encrypted(source):
        raise FileError(ENCRYPTED_ARCHIVE)
    limit = max(1, Path(source).stat().st_size) * state.max_ratio  # RAR/7z không có cỡ nén từng tệp: tính cả gói
    declared = 0

    def bound():
        # Kiểm tra trước khi sang tiêu đề kế: next_header bỏ qua dữ liệu bằng cách giải nén (gói đặc, tar.gz).
        if declared > limit:
            raise FileError(f"Tệp nén vượt tỷ lệ nén tối đa {state.max_ratio} lần.")
        if declared + state.total > state.max_total:
            raise FileError(f"Tệp nén vượt dung lượng giải nén tối đa {state.max_total // 1048576} MB.")

    reader = _Reader(source, plan)
    try:
        seen, listing, count = set(), [], 0
        for name, size, kind in reader.entries():
            if kind == "unsafe":
                raise FileError(f"{label} có đường dẫn hoặc liên kết không an toàn.")
            if kind == "dir" and name in (".", "./"):
                listing.append((name, size, kind))  # thư mục gốc "./" của tar
                continue
            _check_name(name, seen, "", label)
            listing.append((name, size, kind))
            count += kind == "file"
            if state.files + count > state.max_files:
                break  # không đọc tiếp tiêu đề của gói quá nhiều tệp
            if size is not None:
                declared += size
                bound()
            elif kind == "file":
                for block in reader.blocks():  # không khai báo cỡ: đếm khi đọc bỏ, dừng ngay khi vượt
                    declared += len(block)
                    bound()
    finally:
        reader.close()
    files = [item for item in listing if item[2] == "file"]
    if state.files + len(files) > state.max_files:
        raise FileError(f"Tệp nén có hơn {state.max_files} tệp, vượt giới hạn {state.max_files} tệp; anh/chị chia thành nhiều tệp nén nhỏ hơn giúp em.")
    state.files += len(files)

    used = [0]
    reader = _Reader(source, plan)
    try:
        index = 0
        for name, size, kind in reader.entries():
            if index >= len(listing) or listing[index][0] != name:
                raise FileError(BAD_ARCHIVE)  # lượt 2 phải thấy đúng các mục của lượt 1
            index += 1
            if kind != "file":
                continue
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
            nested = archive_kind(base)
            if nested:
                if depth >= nested_depth:
                    raise FileError("Tệp nén lồng nhau quá 1 tầng; anh/chị gửi lại tệp nén không lồng giúp em.")
                state.index += 1
                tmp = state.dest / f"nested-{state.index}"
                _extract_stream(reader, size, state, limit, used, tmp, count_total=False)
                try:
                    _walk(tmp, nested, full + "/", depth + 1, state, nested_depth, members)
                finally:
                    tmp.unlink(missing_ok=True)
                continue
            if ext and ext not in MIME and ext not in MEDIA:
                members.append(Member(full, None, 0, "", f"Loại tệp .{ext} không được hỗ trợ."))
                continue
            if size == 0:
                members.append(Member(full, None, 0, "", "Tệp rỗng."))
                continue
            file, written, digest = _extract_stream(reader, size, state, limit, used)
            if written == 0:
                file.unlink(missing_ok=True)
                members.append(Member(full, None, 0, "", "Tệp rỗng."))
                continue
            members.append(Member(full, file, written, digest))
        if index != len(listing):
            raise FileError(BAD_ARCHIVE)
    finally:
        reader.close()


def unpack_archive(src, dest, kind="zip", max_total=314572800, max_files=500, max_ratio=100, nested_depth=1):
    """Giải nén gói src (kind: "zip", "rar", "7z", "tar", "tgz") vào dest, trả list[Member].
    Lỗi cả gói raise FileError và dọn tệp đã ghi."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    state = _State(dest, max_total, max_files, max_ratio)
    members = []
    try:
        _walk(Path(src), kind, "", 0, state, nested_depth, members)
    except FileError:
        _cleanup(state)
        raise
    except Exception:
        _cleanup(state)
        raise FileError(BAD_ZIP if kind == "zip" else BAD_ARCHIVE) from None
    return members


def unpack_zip(src, dest, **limits):
    return unpack_archive(src, dest, "zip", **limits)


def _cleanup(state):
    for path in state.written:
        path.unlink(missing_ok=True)
