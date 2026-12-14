"""Local-only bounded Zalo downloader and document processor. Never import into FINE."""
import base64
import hashlib
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET

MAX_FILE = 10 * 1024 * 1024
MAX_TOTAL = 50 * 1024 * 1024
MAX_FILES = 100  # tệp thật (không tính thư mục) trong một ZIP đính kèm
MAX_ENTRIES = 300
MAX_TEXT = 1000000
MAX_PAGES = 400  # v1.13.0: PDF/slide tới 400 trang; trang scan cần OCR tối đa MAX_OCR_PAGES
MAX_OCR_PAGES = 80
MAX_DOC = 30 * 1024 * 1024  # v1.13.0: tài liệu chữ tới 30 MiB; ảnh, âm thanh, ZIP giữ 10 MiB
MAX_REQUEST = 45_000_000  # base64 của 30 MiB kèm JSON
DOWNLOAD_SECONDS = 90
MAX_INGEST = 100 * 1024 * 1024  # tệp đính kèm tải thẳng xuống đĩa, không giữ trong bộ nhớ
INGEST_DOWNLOAD_SECONDS = 300
MAX_RATIO = 100
TIMEOUT = 120
MIME = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xls": "application/vnd.ms-excel", "csv": "text/csv", "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation", "ppt": "application/vnd.ms-powerpoint", "doc": "application/msword", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "pdf": "application/pdf", "txt": "text/plain", "md": "text/markdown", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "zip": "application/zip"}
# v1.10.0: đọc thêm các dạng chữ, OpenDocument, RTF và ảnh khác (học từ Zalo Javis: đọc mọi tệp đọc được).
MIME.update({"json": "application/json", "tsv": "text/tab-separated-values", "log": "text/plain", "yaml": "application/yaml",
             "yml": "application/yaml", "xml": "application/xml", "html": "text/html", "htm": "text/html",
             "rtf": "application/rtf", "odt": "application/vnd.oasis.opendocument.text",
             "ods": "application/vnd.oasis.opendocument.spreadsheet", "odp": "application/vnd.oasis.opendocument.presentation",
             "gif": "image/gif", "bmp": "image/bmp", "tif": "image/tiff", "tiff": "image/tiff"})
TEXT_TYPES = ("txt", "md", "csv", "json", "tsv", "log", "yaml", "yml", "xml", "html", "htm")
DOC_TYPES = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "rtf", *TEXT_TYPES}

def size_limit(ext):
    """Giới hạn theo loại: tài liệu chữ 30 MiB, mọi loại khác (ảnh, âm thanh, ZIP, tệp con trong ZIP) 10 MiB."""
    return MAX_DOC if ext in DOC_TYPES else MAX_FILE

def size_error(limit):
    return f"File rỗng hoặc vượt {limit // (1024 * 1024)} MiB."
# Tệp nhận được nhưng bộ đọc không trích chữ: không báo lỗi tệp, trả trạng thái "unsupported" kèm lời nói thật.
# Âm thanh kèm nguyên tệp (<= 10 MiB) để FINE tự chuyển giọng nói thành chữ bằng mô hình của chủ.
MEDIA = {"mp3": ("audio", "audio/mpeg"), "m4a": ("audio", "audio/mp4"), "aac": ("audio", "audio/aac"), "ogg": ("audio", "audio/ogg"),
         "oga": ("audio", "audio/ogg"), "opus": ("audio", "audio/opus"), "wav": ("audio", "audio/wav"), "amr": ("audio", "audio/amr"),
         "flac": ("audio", "audio/flac"), "mp4": ("video", "video/mp4"), "mov": ("video", "video/quicktime"), "3gp": ("video", "video/3gpp"),
         "webm": ("video", "video/webm"), "mkv": ("video", "video/x-matroska"), "avi": ("video", "video/x-msvideo"),
         "rar": ("archive", "application/vnd.rar"), "7z": ("archive", "application/x-7z-compressed"), "gz": ("archive", "application/gzip"),
         "tar": ("archive", "application/x-tar")}
# Không bao giờ nhận, kể cả trong ZIP.
BLOCKED = {"exe", "dll", "bat", "cmd", "com", "msi", "scr", "ps1", "vbs", "js", "jar", "apk", "sh", "lnk", "hta", "reg"}
UNSUPPORTED_TEXT = {"audio": "Tệp âm thanh: bộ đọc tệp không trích được chữ; FINE sẽ chuyển giọng nói thành chữ nếu có mô hình phù hợp.",
                    "video": "Tệp video: chưa đọc được nội dung; anh gửi ảnh chụp màn hình hoặc mô tả bằng chữ giúp em.",
                    "archive": "Tệp nén RAR/7z/GZ/TAR chưa đọc được; anh nén lại dạng ZIP rồi gửi giúp em.",
                    "other": "Loại tệp này chưa đọc được nội dung; anh gửi lại dạng PDF, Word, Excel, ảnh hoặc chữ giúp em."}
# Zalo file server trả 202 (hoặc 200 rỗng) vài giây sau khi gửi tệp: hỏi lại theo các nhịp này (Zalo Javis, PR #1642).
ACCEPTED_BACKOFF = (0.8, 1.5, 2.5, 4.0)
CDNS = ("zadn.vn", "zdn.vn", "zalo.me", "zaloapp.com")
# Verified Zalo file chain: file-stal-N.dlfl.vn -> file-stal-N.flchat.vn -> file-stal-N-aka-XX.dlmd.me.
# Zalo also serves files from other numbered nodes of the same domains (seen in FINE logs 06-12/12/2026:
# fg40/fg41.dlfl.vn, do37.dlfl.vn, video-stal-29/44.dlmd.me). Allow one numbered label on these three
# domains only: short letters, optional "-letters", then 1-3 digits, optional "-aka-xx". Bare domains and
# named subdomains (www, api, other...) stay blocked; HTTPS, public pinned IP and per-redirect checks still apply.
FILE_CDN_HOST = re.compile(r"[a-z]{1,5}(?:-[a-z]{1,5})?-?[0-9]{1,3}(?:-aka-[a-z]{2,8})?\.(?:dlfl\.vn|flchat\.vn|dlmd\.me)")
MAX_REDIRECTS = 3

class FileError(Exception):
    pass

def safe_name(value):
    if not isinstance(value, str) or not value or len(value) > 180 or re.search(r"[\\/:\x00-\x1f]", value) or value in (".", ".."):
        raise FileError("Tên file không an toàn.")
    ext = value.rsplit(".", 1)[-1].lower()
    if ext not in MIME:
        raise FileError("Loại file không được hỗ trợ.")
    return ext

def name_ok(value):
    """Chỉ kiểm tên an toàn, không đòi đuôi quen: tệp Zalo đôi khi không có đuôi, loại tệp được nhận diện sau khi tải."""
    if not isinstance(value, str) or not value or len(value) > 180 or re.search(r"[\\/:\x00-\x1f]", value) or value in (".", ".."):
        raise FileError("Tên file không an toàn.")
    return value

def ext_of(value):
    return value.rsplit(".", 1)[-1].lower() if "." in value else ""

def sniff_ext(data):
    """Đoán loại tệp theo byte đầu (Zalo Javis `_with_suffix`). Trả "" nếu không nhận ra."""
    head = data[:16]
    for magic, ext in ((b"%PDF-", "pdf"), (b"\x89PNG", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF8", "gif"), (b"{\\rtf", "rtf"),
                       (bytes.fromhex("d0cf11e0a1b11ae1"), "doc"), (b"Rar!", "rar"), (b"7z\xbc\xaf", "7z"), (b"ID3", "mp3"),
                       (b"#!AMR", "amr"), (b"OggS", "ogg"), (b"BM", "bmp")):
        if head.startswith(magic):
            return ext
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[4:8] == b"ftyp":
        return "m4a" if head[8:11] in (b"M4A", b"M4B") else "mp4"
    if head[:4] == b"PK\x03\x04":
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except Exception:
            return ""
        for part, ext in (("word/", "docx"), ("xl/", "xlsx"), ("ppt/", "pptx")):
            if any(n.startswith(part) for n in names):
                return ext
        if "content.xml" in names and "mimetype" in names:
            kind = zipfile.ZipFile(io.BytesIO(data)).read("mimetype")[:80]
            return "odt" if b"text" in kind else "ods" if b"spreadsheet" in kind else "odp" if b"presentation" in kind else "zip"
        return "zip"
    try:
        sample = data[:4096].decode("utf-8")
        if sample.strip() and "\x00" not in sample:
            return "txt"
    except UnicodeError:
        pass
    return ""

def unsupported(name, data, ext):
    kind, mime = MEDIA.get(ext, ("other", "application/octet-stream"))
    result = {"fileName": name, "mimeType": mime, "processingState": "unsupported", "fileKind": kind,
              "processingError": UNSUPPORTED_TEXT[kind]}
    if kind == "audio" and len(data) <= MAX_FILE:
        result["contentBase64"] = base64.b64encode(data).decode("ascii")
    return result

def validate_url(value, resolver=socket.getaddrinfo):
    try:
        url = urllib.parse.urlsplit(value)
        host = (url.hostname or "").lower()
        allowed_host = bool(FILE_CDN_HOST.fullmatch(host)) or any(host == d or host.endswith("." + d) for d in CDNS)
        if url.scheme != "https" or url.username or url.password or url.port not in (None, 443) or url.fragment:
            raise ValueError("scheme")
        if not allowed_host:
            raise ValueError("host")
        addresses = list(dict.fromkeys(row[4][0] for row in resolver(host, 443, type=socket.SOCK_STREAM)))
        if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
            raise ValueError("private")
        return host, urllib.parse.urlunsplit(("", "", url.path or "/", url.query, "")), addresses[0]
    except Exception as error:
        raise FileError(url_error(value, error)) from None

def url_error(value, error):
    """Lý do từ chối kèm tên máy chủ (không kèm đường dẫn hay tham số) để tra được CDN mới của Zalo."""
    try:
        parts = urllib.parse.urlsplit(str(value))
        host = re.sub(r"[^a-z0-9.-]", "", (parts.hostname or "").lower())[:80] or "không rõ"
        scheme = re.sub(r"[^a-z]", "", (parts.scheme or "").lower())[:8] or "không rõ"
    except Exception:
        host, scheme = "không rõ", "không rõ"
    reason = str(error) if isinstance(error, ValueError) else ""
    if reason == "host":
        return f"Máy chủ tệp lạ, chưa nằm trong danh sách Zalo cho phép (máy chủ: {host})."
    if reason == "private":
        return f"Đường tải file trỏ vào mạng nội bộ (máy chủ: {host})."
    if reason == "scheme":
        return f"Đường tải file không hợp lệ (giao thức: {scheme}, máy chủ: {host})."
    return "Đường tải file không hợp lệ hoặc trỏ vào mạng nội bộ."

def download(value, resolver=socket.getaddrinfo, connection_factory=http.client.HTTPSConnection, sleep=time.sleep, limit=MAX_FILE):
    return _follow(value, resolver, connection_factory, sleep, limit, DOWNLOAD_SECONDS, None)

def download_to(value, dest, limit=MAX_INGEST, resolver=socket.getaddrinfo, connection_factory=http.client.HTTPSConnection, sleep=time.sleep):
    """Tải theo luồng xuống `dest` (ghi .part rồi đổi tên). Trả (số byte, sha256 hex)."""
    dest = Path(dest)
    part = dest.with_suffix(".part")
    digest = hashlib.sha256()
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        raise FileError("Không tạo được tệp tạm để tải về.") from None
    try:
        with os.fdopen(fd, "wb") as out:
            def sink(chunk):
                digest.update(chunk)
                out.write(chunk)
            size = _follow(value, resolver, connection_factory, sleep, limit, INGEST_DOWNLOAD_SECONDS, sink)
        os.replace(part, dest)
        return size, digest.hexdigest()
    except FileError:
        _unlink(part)
        raise
    except Exception:
        _unlink(part)
        raise FileError("Không ghi được tệp tải về xuống đĩa.") from None

def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass

def _follow(value, resolver, connection_factory, sleep, limit, seconds, sink):
    deadline = time.monotonic() + seconds
    hops = waits = 0
    while hops <= MAX_REDIRECTS:
        result = _download_once(value, resolver, connection_factory, deadline, limit, sink, seconds)
        if isinstance(result, (bytes, int)):
            return result
        if result is None:
            # 202 hoặc 200 rỗng: tệp chưa sẵn sàng trên máy chủ Zalo, hỏi lại sau một nhịp.
            if waits >= len(ACCEPTED_BACKOFF) or time.monotonic() + ACCEPTED_BACKOFF[waits] >= deadline:
                raise FileError("Máy chủ Zalo chưa trả tệp (tệp chưa sẵn sàng); anh gửi lại tệp giúp em.")
            sleep(ACCEPTED_BACKOFF[waits])
            waits += 1
            continue
        # Each redirect target is validated again (HTTPS, exact CDN host, public pinned IP).
        value = urllib.parse.urljoin(value, result)
        hops += 1
    raise FileError("Đường tải file chuyển hướng quá nhiều lần.")

def _download_once(value, resolver, connection_factory, deadline, limit=MAX_FILE, sink=None, seconds=DOWNLOAD_SECONDS):
    label = f"{limit // (1024 * 1024)} {'MB' if sink else 'MiB'}"
    host, path, address = validate_url(value, resolver)
    conn = connection_factory(host, timeout=30, context=ssl.create_default_context())
    # TLS still verifies the original CDN hostname; the TCP socket uses the validated IP.
    conn._create_connection = lambda _target, timeout=30, source_address=None: socket.create_connection((address, 443), timeout, source_address)
    try:
        conn.request("GET", path, headers={"Accept": "application/octet-stream", "Accept-Encoding": "identity"})
        response = conn.getresponse()
        if response.status in (301, 302, 303, 307, 308):
            location = response.getheader("Location")
            if not location or len(location) > 2048:
                raise FileError("Đường tải file chuyển hướng không hợp lệ.")
            return location
        if 300 <= response.status < 400:
            raise FileError("Đường tải file chuyển hướng không hợp lệ.")
        if response.status == 202:
            return None
        if response.status != 200:
            raise FileError("CDN không cho tải file hoặc URL đã hết hạn.")
        size = response.getheader("Content-Length")
        if size is not None and (not size.isdecimal() or int(size) > limit):
            raise FileError(f"File vượt {label} hoặc có độ dài không hợp lệ.")
        if response.getheader("Content-Encoding", "identity") not in ("identity", ""):
            raise FileError("CDN trả dữ liệu nén HTTP không được hỗ trợ.")
        chunks, total = [], 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FileError(f"Tải file quá thời gian {seconds} giây.")
            if conn.sock:
                conn.sock.settimeout(remaining)
            chunk = response.read(min(65536, limit + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise FileError(f"File vượt {label}.")
            if sink:
                try:
                    sink(chunk)
                except OSError:
                    raise FileError("Đĩa đầy hoặc không ghi được tệp tải về.") from None
            else:
                chunks.append(chunk)
        if not total and response.status == 200:
            return None
        if not total or size is not None and total != int(size):
            raise FileError("File tải chưa đầy đủ hoặc rỗng.")
        return total if sink else b"".join(chunks)
    except FileError:
        raise
    except Exception:
        raise FileError("Không tải được file; không tự thử lại.") from None
    finally:
        conn.close()

def checked_zip(data, office=False):
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        entries = archive.infolist()
        files = [e for e in entries if not e.is_dir()]
        if not files:
            raise FileError("ZIP không có file để xử lý.")
        if office:
            if len(entries) > 500:
                raise FileError("Tệp Office có quá nhiều thành phần.")
        elif len(files) > MAX_FILES or len(entries) > MAX_ENTRIES:
            raise FileError(f"ZIP có {len(files)} tệp, vượt giới hạn {MAX_FILES} tệp; anh/chị chia thành nhiều ZIP nhỏ hơn giúp em.")
        total, seen, output = 0, set(), []
        for entry in entries:
            name = unicodedata.normalize("NFC", entry.orig_filename)
            parts = name.split("/")
            if not name or name.startswith("/") or "\\" in name or ":" in name or "\x00" in name or any(p in ("..", ".") for p in parts) or stat.S_ISLNK(entry.external_attr >> 16):
                raise FileError("ZIP có đường dẫn hoặc liên kết không an toàn.")
            canonical = name.rstrip("/").casefold()
            if canonical in seen:
                raise FileError("ZIP có tên file trùng nhau.")
            seen.add(canonical)
            if entry.flag_bits & 1 or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise FileError("ZIP mã hóa hoặc phương pháp nén không được hỗ trợ.")
            if entry.is_dir():
                continue
            total += entry.file_size
            member_limit = MAX_DOC if office else MAX_FILE  # thành phần trong Word/Excel 30 MiB theo tệp mẹ
            if entry.file_size > member_limit or total > MAX_TOTAL or entry.file_size > max(1, entry.compress_size) * MAX_RATIO:
                raise FileError("ZIP vượt dung lượng giải nén 50 MiB hoặc tỷ lệ nén 100 lần.")
            if not office:
                ext = ext_of(name_ok(PurePosixPath(name).name))
                if ext == "zip":
                    raise FileError("Không xử lý ZIP lồng nhau.")
                if ext in BLOCKED:
                    raise FileError("ZIP chứa tệp chạy được (" + ext + "); không nhận.")
            # Bounded reads, CRC verification, no extraction to filesystem.
            with archive.open(entry) as stream:
                content = stream.read(member_limit + 1)
            if len(content) != entry.file_size or len(content) > member_limit:
                raise FileError("ZIP khai báo sai dung lượng hoặc đọc thiếu file.")
            output.append((name, content))
        return output
    except FileError:
        raise
    except Exception:
        raise FileError("ZIP không hợp lệ hoặc dữ liệu bị hỏng.") from None

def classified(text):
    return any(re.match(r"^(?:ĐỘ MẬT[:\s]*)?(?:TUYỆT MẬT|TỐI MẬT|MẬT)(?:$|[\s.:\-–()])", line.strip(), re.I) for line in text.splitlines())

def bounded_text(text):
    if not text.strip():
        raise FileError("File không có văn bản đọc được.")
    if len(text) > MAX_TEXT:
        raise FileError("Văn bản vượt 1.000.000 ký tự; không tự cắt.")
    if classified(text):
        raise FileError("Tài liệu có dấu MẬT bị chặn; không gửi chữ hoặc file cho FINE.")
    return text.strip()

def command(args, cwd, deadline, output=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FileError("Xử lý file quá 120 giây.")
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, check=True, timeout=remaining, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
            stdout.seek(0)
            result = stdout.read(MAX_FILE + 1)
            if len(result) > MAX_FILE:
                raise FileError("Kết quả bộ đọc vượt giới hạn.")
            return result.decode("utf-8", errors="strict") if output is None else output
    except subprocess.TimeoutExpired:
        raise FileError("Xử lý file quá 120 giây; không tự thử lại.") from None
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        raise FileError("Bộ đọc/OCR cục bộ chưa sẵn sàng hoặc file không hợp lệ.") from None

def safe_xml(files, name):
    raw = files.get(name)
    if raw is None:
        return None
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise FileError("Tệp Office có thực thể XML không an toàn.")
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        raise FileError("Tệp Office bị hỏng.") from None

def col_index(ref):
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + (ord(ch.upper()) - 64)
    return max(n - 1, 0)

def cell_number(value):
    """Rút gọn số thực dài do Excel lưu (0.30000000000000004 -> 0.3); giữ nguyên chữ."""
    if not re.fullmatch(r"-?\d+\.\d{7,}(?:[eE][-+]?\d+)?|-?\d+(?:\.\d+)?[eE][-+]?\d+", value):
        return value
    try:
        number = float(value)
    except ValueError:
        return value
    return str(int(number)) if number.is_integer() and abs(number) < 1e15 else f"{number:.10g}"

def xlsx_rows(root, ns, shared):
    """Mỗi dòng là dict cột -> chữ, không đệm ô trống."""
    for row in root.iter(ns + "row"):
        cells, nxt = {}, 0
        for c in row.iter(ns + "c"):
            kind, v = c.get("t"), c.find(ns + "v")
            if kind == "s" and v is not None and (v.text or "").isdigit() and int(v.text) < len(shared):
                val = shared[int(v.text)]
            elif kind == "inlineStr":
                val = "".join(t.text or "" for t in c.iter(ns + "t"))
            else:
                val = v.text if v is not None and v.text else ""
                if kind in (None, "n"):
                    val = cell_number(val)
            col = col_index(c.get("r", "")) if c.get("r") else nxt
            nxt = col + 1
            val = re.sub(r"\s+", " ", val).strip()
            if val:
                cells[col] = val
        if cells:
            yield cells

def xlsx_sheet_lines(rows):
    """Bỏ cột trống toàn sheet, gộp dòng lặp liên tiếp; trả các dòng TSV đã lọc."""
    used = sorted({col for row in rows for col in row})
    lines, last, repeat = [], None, 0
    for row in rows:
        line = "\t".join(row.get(col, "") for col in used).rstrip("\t")
        if line == last:
            repeat += 1
            continue
        if repeat:
            lines.append(f"(lặp lại dòng trên {repeat} lần)")
            repeat = 0
        lines.append(line)
        last = line
    if repeat:
        lines.append(f"(lặp lại dòng trên {repeat} lần)")
    return lines

def fit_sheets(sheets, budget):
    """Bảng vẫn quá dài sau khi lọc: giữ phần đầu (tiêu đề) và phần cuối mỗi sheet, ghi rõ dòng đã lược."""
    total = sum(len(t) + 1 for _, lines in sheets for t in lines)
    if total <= budget:
        return sheets, []
    out, notes = [], []
    for name, lines in sheets:
        size = sum(len(t) + 1 for t in lines)
        share = max(2000, int(budget * size / total))
        if size <= share:
            out.append((name, lines))
            continue
        head, tail, used = [], [], 0
        for line in lines:
            if used + len(line) + 1 > share * 0.8:
                break
            head.append(line)
            used += len(line) + 1
        for line in reversed(lines[len(head):]):
            if used + len(line) + 1 > share:
                break
            tail.insert(0, line)
            used += len(line) + 1
        cut = len(lines) - len(head) - len(tail)
        if cut > 0:
            first = len(head) + 1
            notes.append(f"sheet \"{name}\": lược {cut}/{len(lines)} dòng (dòng {first}-{first + cut - 1} sau khi lọc)")
            out.append((name, head + [f"[... đã lược {cut} dòng ở giữa do bảng quá dài; hỏi theo tên/mã để em đọc đoạn đó ...]"] + tail))
        else:
            out.append((name, lines))
    return out, notes

def xlsx_text(data):
    """Đọc XLSX thuần Python, chỉ lấy chữ: bỏ định dạng, ô và cột trống, sheet ẩn, số thực dài, dòng lặp."""
    files = dict(checked_zip(data, office=True))
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    rns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    shared = []
    sst = safe_xml(files, "xl/sharedStrings.xml")
    if sst is not None:
        shared = [re.sub(r"\s+", " ", "".join(t.text or "" for t in si.iter(ns + "t"))).strip() for si in sst.iter(ns + "si")]
    wb = safe_xml(files, "xl/workbook.xml")
    if wb is None:
        raise FileError("XLSX không có workbook.")
    rels = safe_xml(files, "xl/_rels/workbook.xml.rels")
    relmap = {r.get("Id"): r.get("Target", "") for r in (rels if rels is not None else [])}
    sheets, hidden, raw = [], [], 0
    for sheet in wb.iter(ns + "sheet"):
        name = sheet.get("name") or "Sheet"
        if sheet.get("state") in ("hidden", "veryHidden"):
            hidden.append(name)
            continue
        target = relmap.get(sheet.get(rns + "id"), "")
        path = target.lstrip("/") if target.startswith("/") else "xl/" + target
        root = safe_xml(files, path)
        if root is None:
            continue
        rows = list(xlsx_rows(root, ns, shared))
        raw += sum(len(v) for row in rows for v in row.values())
        if raw > MAX_TEXT * 8:
            raise FileError("Bảng tính quá lớn kể cả khi chỉ lấy chữ (trên 4 triệu ký tự); anh tách sheet cần xem rồi gửi lại.")
        lines = xlsx_sheet_lines(rows)
        if lines:
            sheets.append((name, lines))
    if not sheets:
        raise FileError("File không có văn bản đọc được.")
    notes = []
    if hidden:
        notes.append("bỏ qua sheet ẩn: " + ", ".join(hidden[:10]))
    sheets, cut = fit_sheets(sheets, MAX_TEXT - 4000)
    notes += cut
    head = "[Bảng tính đã lọc chỉ lấy chữ: bỏ định dạng, ô/cột trống, dòng lặp" + ("; " + "; ".join(notes) if notes else "") + "]"
    body = "\n\n".join("## " + name + "\n" + "\n".join(lines) for name, lines in sheets)
    return bounded_text(head + "\n\n" + body)

def pptx_text(data):
    files = dict(checked_zip(data, office=True))
    ans = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    slides = sorted((n for n in files if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1])[1]))
    out = []
    for i, name in enumerate(slides, 1):
        root = safe_xml(files, name)
        paras = ["".join(t.text or "" for t in p.iter(ans + "t")) for p in root.iter(ans + "p")]
        out.append(f"## Trang {i}\n" + "\n".join(x for x in paras if x.strip()))
    return bounded_text("\n\n".join(out))

class _HtmlText(__import__("html.parser").parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skip = [], 0
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        elif tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.parts.append("\n")
    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self.skip:
            self.skip -= 1
    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

def html_text(text):
    parser = _HtmlText()
    parser.feed(text)
    parser.close()
    return re.sub(r"\n\s*\n+", "\n\n", "".join(parser.parts))

def needs_ocr(text):
    return len(re.sub(r"\s", "", text)) < 25

def pdf_page_count(source, work, deadline):
    info = command(["pdfinfo", str(source)], work, deadline)
    pages = re.search(r"^Pages:\s+(\d+)", info, re.M)
    if not pages or not 1 <= int(pages[1]) <= MAX_PAGES or re.search(r"^Encrypted:\s+yes", info, re.M):
        raise FileError(f"PDF vượt {MAX_PAGES} trang, mã hóa hoặc không hợp lệ.")
    return int(pages[1])

def pdf_page_texts(source, count, work, deadline):
    """Một lần pdftotext cho cả tệp (nhanh với 400 trang), tách theo ký tự sang trang \\f.
    Số trang tách ra không khớp thì đọc lại từng trang để không lệch trang."""
    target = work / "all-pages.txt"
    command(["pdftotext", "-layout", str(source), str(target)], work, deadline)
    if target.stat().st_size > 4 * MAX_TEXT:
        raise FileError("Chữ PDF vượt giới hạn.")
    parts = target.read_text("utf-8", errors="replace").split("\f")
    if len(parts) == count + 1 and not parts[-1].strip():
        parts = parts[:-1]
    if len(parts) == count:
        return [part.strip() for part in parts]
    texts = []
    for page in range(1, count + 1):
        one = work / "page.txt"
        command(["pdftotext", "-f", str(page), "-l", str(page), "-layout", str(source), str(one)], work, deadline)
        if one.stat().st_size > 4 * MAX_TEXT:
            raise FileError("Chữ PDF vượt giới hạn.")
        texts.append(one.read_text("utf-8", errors="replace").strip())
    return texts

def pdf_text(source, work, deadline):
    count = pdf_page_count(source, work, deadline)
    texts = pdf_page_texts(source, count, work, deadline)
    scanned = [index for index, text in enumerate(texts) if needs_ocr(text)]
    if len(scanned) > MAX_OCR_PAGES:
        raise FileError(f"PDF có {len(scanned)} trang ảnh scan cần nhận dạng chữ, vượt {MAX_OCR_PAGES} trang; anh/chị tách tệp hoặc gửi bản Word giúp em.")
    results = []
    for index, text in enumerate(texts):
        if index in scanned:
            if classified(text):
                raise FileError("Tài liệu có dấu MẬT bị chặn; không gửi chữ hoặc file cho FINE.")
            page = index + 1
            command(["pdftoppm", "-f", str(page), "-l", str(page), "-singlefile", "-scale-to", "2400", "-png", str(source), str(work / "page")], work, deadline)
            text = ocr(work / "page.png", work, deadline)
        results.append(text)
        if classified(text):
            raise FileError("Tài liệu có dấu MẬT bị chặn; không gửi chữ hoặc file cho FINE.")
        if sum(len(part) for part in results) > MAX_TEXT:
            raise FileError("Văn bản vượt 1.000.000 ký tự; không tự cắt.")
    return bounded_text("\n\n".join(results))

def extract(name, data, work, deadline, limit=None):
    ext = safe_name(name)
    limit = limit or size_limit(ext)
    if not data or len(data) > limit:
        raise FileError(size_error(limit))
    if ext in TEXT_TYPES:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            if ext in ("csv", "tsv", "log"):
                text = data.decode("cp1258", errors="replace")
            else:
                raise FileError("File chữ phải là UTF-8.") from None
        if "\x00" in text:
            raise FileError("Tệp không phải văn bản.")
        return bounded_text(html_text(text) if ext in ("html", "htm") else text)
    if ext == "xlsx":
        return xlsx_text(data)
    if ext == "pptx":
        return pptx_text(data)
    if ext == "docx":
        files = dict(checked_zip(data, office=True))
        xml = files.get("word/document.xml")
        if not xml or b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
            raise FileError("DOCX không hợp lệ hoặc có thực thể XML không an toàn.")
        try:
            root = ET.fromstring(xml)
            return bounded_text("\n".join("".join(p.itertext()) for p in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p")))
        except ET.ParseError:
            raise FileError("DOCX bị hỏng.") from None
    if os.environ.get("FINE_FILE_SANDBOX") != "1":
        raise FileError("OCR/PDF/DOC phải chạy trong vùng xử lý cục bộ không có mạng.")
    source = work / ("input." + ext)
    source.write_bytes(data)
    if ext == "doc":
        if not data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
            raise FileError("File DOC không đúng định dạng.")
        command(["libreoffice", "-env:UserInstallation=file://" + str(work / "lo-profile"), "--headless", "--convert-to", "docx", "--outdir", str(work), str(source)], work, deadline)
        converted = work / "input.docx"
        if not converted.exists() or converted.stat().st_size > limit:
            raise FileError("Chưa chuyển được DOC sang DOCX.")
        return extract("input.docx", converted.read_bytes(), work, deadline, limit)
    if ext in ("rtf", "odt", "ods", "odp"):
        if (ext == "rtf" and not data.startswith(b"{\\rtf")) or (ext != "rtf" and not data.startswith(b"PK\x03\x04")):
            raise FileError("Tệp không đúng định dạng " + ext.upper() + ".")
        target = {"rtf": "docx", "odt": "docx", "ods": "xlsx", "odp": "pptx"}[ext]
        command(["libreoffice", "-env:UserInstallation=file://" + str(work / "lo-profile"), "--headless", "--convert-to", target, "--outdir", str(work), str(source)], work, deadline)
        converted = work / ("input." + target)
        if not converted.exists() or converted.stat().st_size > limit:
            raise FileError("Chưa chuyển được tệp " + ext.upper() + ".")
        return extract("input." + target, converted.read_bytes(), work, deadline, limit)
    if ext in ("xls", "ppt"):
        if not data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
            raise FileError("File Office cũ không đúng định dạng.")
        target = "xlsx" if ext == "xls" else "pptx"
        command(["libreoffice", "-env:UserInstallation=file://" + str(work / "lo-profile"), "--headless", "--convert-to", target, "--outdir", str(work), str(source)], work, deadline)
        converted = work / ("input." + target)
        if not converted.exists() or converted.stat().st_size > limit:
            raise FileError("Chưa chuyển được tệp Office cũ.")
        return extract("input." + target, converted.read_bytes(), work, deadline, limit)
    if ext == "pdf":
        if not data.startswith(b"%PDF-"):
            raise FileError("File không đúng định dạng PDF.")
        return pdf_text(source, work, deadline)
    if ext in ("png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff"):
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = 20000000
        try:
            with Image.open(source) as image:
                expected = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP", "gif": "GIF", "bmp": "BMP", "tif": "TIFF", "tiff": "TIFF"}[ext]
                if image.format != expected:
                    raise FileError("Nội dung ảnh không khớp loại file.")
                if image.width * image.height > 20000000 or (getattr(image, "n_frames", 1) != 1 and ext not in ("gif", "tif", "tiff")):
                    raise FileError("Ảnh vượt 20 triệu điểm ảnh hoặc có nhiều khung.")
                image.seek(0)  # GIF động, TIFF nhiều trang: đọc khung đầu
                image.convert("RGB").save(work / "image.png")
        except FileError:
            raise
        except Exception:
            raise FileError("Ảnh không hợp lệ hoặc quá lớn.") from None
        return bounded_text(ocr(work / "image.png", work, deadline))
    raise FileError("Loại file chưa đọc được.")

def extract_path(name, path, work, deadline):
    """Như extract nhưng đọc từ đĩa: PDF đọc thẳng từ path, loại khác đọc byte; giới hạn byte là MAX_INGEST."""
    path = Path(path)
    ext = safe_name(name)
    size = path.stat().st_size
    if not size or size > MAX_INGEST:
        raise FileError(size_error(MAX_INGEST))
    if ext == "pdf":
        with open(path, "rb") as handle:
            if handle.read(5) != b"%PDF-":
                raise FileError("File không đúng định dạng PDF.")
        if os.environ.get("FINE_FILE_SANDBOX") != "1":
            raise FileError("OCR/PDF/DOC phải chạy trong vùng xử lý cục bộ không có mạng.")
        return pdf_text(path, work, deadline)
    if ext in TEXT_TYPES and size > 4 * MAX_TEXT:
        raise FileError("Tệp chữ vượt 4 MB nên chưa đọc được.")
    if size > MAX_DOC:
        raise FileError(f"Tệp vượt {MAX_DOC // (1024 * 1024)} MiB nên chưa đọc được chữ.")
    return extract(name, path.read_bytes(), work, deadline, MAX_DOC)

def ocr(path, work, deadline):
    return command(["tesseract", str(path), "stdout", "-l", "vie+eng", "--psm", "3"], work, deadline)

def typed(name, data):
    """(tên có đuôi đúng, đuôi). Tệp không đuôi hoặc đuôi lạ được nhận diện theo byte đầu."""
    ext = ext_of(name_ok(name))
    if ext in MIME or ext in MEDIA or ext in BLOCKED:
        return name, ext
    sniffed = sniff_ext(data)
    if not sniffed:
        return name, ext
    return (name[:170] + "." + sniffed), sniffed

def process(name, data):
    if not data or len(data) > MAX_DOC:
        raise FileError(size_error(MAX_DOC))
    name, ext = typed(name, data)
    if len(data) > size_limit(ext):
        raise FileError(size_error(size_limit(ext)))
    if ext in BLOCKED:
        raise FileError("Tệp chạy được (" + ext + ") không được nhận.")
    if ext not in MIME:
        return unsupported(name, data, ext)
    deadline = time.monotonic() + TIMEOUT
    with tempfile.TemporaryDirectory(prefix="fine-zalo-") as directory:
        work = Path(directory)
        members = checked_zip(data) if ext == "zip" else [(name, data)]
        if not members:
            raise FileError("ZIP không có file để xử lý.")
        texts = []
        listing = []
        for index, (member, content) in enumerate(members):
            folder = work / str(index)
            folder.mkdir(mode=0o700)
            if ext == "zip":
                # Một tệp con không đọc được không làm hỏng cả ZIP; MẬT vẫn chặn cả gói.
                child, child_ext = typed(PurePosixPath(member).name, content)
                try:
                    if child_ext not in MIME:
                        raise FileError(UNSUPPORTED_TEXT[MEDIA.get(child_ext, ("other",))[0]])
                    text = extract(child, content, folder, deadline)
                except FileError as error:
                    if "MẬT" in str(error):
                        raise
                    text = "[Tệp này chưa đọc được: " + str(error) + "]"
                    listing.append({"name": member, "size": len(content), "chars": 0, "skipped": True, "reason": str(error)})
                    texts.append((member, text))
                    continue
            else:
                text = extract(PurePosixPath(member).name, content, folder, deadline)
            texts.append((member, text))
            listing.append({"name": member, "size": len(content), "chars": len(text)})
            if time.monotonic() > deadline:
                raise FileError("Xử lý file quá 120 giây.")
        if ext == "zip" and all(item.get("skipped") for item in listing):
            raise FileError("Không đọc được tệp nào trong ZIP.")
        combined = bounded_text("\n\n".join(f"# {member}\n\n{text}" for member, text in texts) if ext == "zip" else texts[0][1])
    # Archive stays one attachment: no silent truncation to the webhook's three-file limit.
    # Tệp trên 10 MiB chỉ gửi chữ đã đọc (không kèm bản gốc) để tin đẩy sang FINE không vượt giới hạn.
    original = {"contentBase64": base64.b64encode(data).decode("ascii")} if len(data) <= MAX_FILE else {"originalOmitted": True}
    return {"fileName": name, "mimeType": MIME[ext], **original, "sizeBytes": len(data), "extractedText": combined, "processingState": "done", "memberCount": len(texts), **({"archive": True, "members": listing} if ext == "zip" else {})}

def main():
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise FileError("Yêu cầu vượt 45 MB.")
        request = json.loads(raw)
        if len(sys.argv) > 1 and sys.argv[1] == "drive":
            import google_drive
            name, data = google_drive.fetch(request.get("url", ""))
            print(json.dumps({"ok": True, "fileName": name, "contentBase64": base64.b64encode(data).decode("ascii"), "sizeBytes": len(data)}, ensure_ascii=False))
            return
        name = request.get("fileName")
        name_ok(name)
        if len(sys.argv) > 1 and sys.argv[1] == "download-to":
            size, digest = download_to(request.get("url", ""), Path(request.get("dest", "")))
            print(json.dumps({"ok": True, "size": size, "sha256": digest}))
            return
        if len(sys.argv) > 1 and sys.argv[1] == "download":
            # Chưa biết loại chắc chắn trước khi tải: tệp không đuôi được tải tới 30 MiB rồi xét lại theo byte đầu.
            ext = ext_of(name)
            data = download(request.get("url", ""), limit=size_limit(ext) if ext else MAX_DOC)
            result = {"contentBase64": base64.b64encode(data).decode("ascii"), "fileName": name}
        else:
            try:
                data = base64.b64decode(request.get("contentBase64", ""), validate=True)
            except Exception:
                raise FileError("Nội dung base64 không hợp lệ.") from None
            result = process(name, data)
        print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    except FileError as error:
        print(json.dumps({"ok": False, "processingState": "error", "error": str(error)}, ensure_ascii=False))
        sys.exit(1)
    except Exception:
        print(json.dumps({"ok": False, "processingState": "error", "error": "Bộ xử lý tệp gặp lỗi; không tự thử lại."}, ensure_ascii=False))
        sys.exit(1)

if __name__ == "__main__":
    main()