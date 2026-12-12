"""Local-only bounded Zalo downloader and document processor. Never import into FINE."""
import base64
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
MAX_TEXT = 2000000
MAX_PAGES = 400  # v1.13.0: PDF/slide tới 400 trang; trang scan cần OCR tối đa MAX_OCR_PAGES
MAX_OCR_PAGES = 80
MAX_DOC = 30 * 1024 * 1024  # v1.13.0: tài liệu chữ tới 30 MiB; ảnh, ZIP giữ 10 MiB
MAX_REQUEST = 45_000_000
DOWNLOAD_SECONDS = 90
DOC_TYPES = {"pdf", "doc", "docx", "xlsx", "pptx", "txt", "md"}
MAX_RATIO = 100
TIMEOUT = 120
MIME = {"doc": "application/msword", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation", "pdf": "application/pdf", "txt": "text/plain", "md": "text/markdown", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "zip": "application/zip"}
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

def size_limit(ext):
    """Tài liệu chữ 30 MiB; ảnh, ZIP và tệp con trong ZIP 10 MiB."""
    return MAX_DOC if ext in DOC_TYPES else MAX_FILE

def size_error(limit):
    return f"File rỗng hoặc vượt {limit // (1024 * 1024)} MiB."

def safe_name(value):
    if not isinstance(value, str) or not value or len(value) > 180 or re.search(r"[\\/:\x00-\x1f]", value) or value in (".", ".."):
        raise FileError("Tên file không an toàn.")
    ext = value.rsplit(".", 1)[-1].lower()
    if ext not in MIME:
        raise FileError("Loại file không được hỗ trợ.")
    return ext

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

def download(value, resolver=socket.getaddrinfo, connection_factory=http.client.HTTPSConnection, limit=MAX_FILE):
    deadline = time.monotonic() + DOWNLOAD_SECONDS
    for _hop in range(MAX_REDIRECTS + 1):
        result = _download_once(value, resolver, connection_factory, deadline, limit)
        if isinstance(result, bytes):
            return result
        # Each redirect target is validated again (HTTPS, exact CDN host, public pinned IP).
        value = urllib.parse.urljoin(value, result)
    raise FileError("Đường tải file chuyển hướng quá nhiều lần.")

def _download_once(value, resolver, connection_factory, deadline, limit=MAX_FILE):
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
        if response.status != 200:
            raise FileError("CDN không cho tải file hoặc URL đã hết hạn.")
        size = response.getheader("Content-Length")
        if size is not None and (not size.isdecimal() or int(size) > limit):
            raise FileError(f"File vượt {limit // (1024 * 1024)} MiB hoặc có độ dài không hợp lệ.")
        if response.getheader("Content-Encoding", "identity") not in ("identity", ""):
            raise FileError("CDN trả dữ liệu nén HTTP không được hỗ trợ.")
        chunks, total = [], 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FileError(f"Tải file quá thời gian {DOWNLOAD_SECONDS} giây.")
            if conn.sock:
                conn.sock.settimeout(remaining)
            chunk = response.read(min(65536, limit + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise FileError(f"File vượt {limit // (1024 * 1024)} MiB.")
            chunks.append(chunk)
        if not total or size is not None and total != int(size):
            raise FileError("File tải chưa đầy đủ hoặc rỗng.")
        return b"".join(chunks)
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
                import processor as legacy
                try:
                    ext = legacy.ext_of(legacy.name_ok(PurePosixPath(name).name))
                except legacy.FileError as error:
                    raise FileError(str(error)) from None
                if ext == "zip":
                    raise FileError("Không xử lý ZIP lồng nhau.")
                if ext in legacy.BLOCKED:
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
        raise FileError("Văn bản vượt 2.000.000 ký tự; không tự cắt.")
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

def needs_ocr(text):
    return len(re.sub(r"\s", "", text)) < 25

def pdf_page_count(source, work, deadline):
    info = command(["pdfinfo", str(source)], work, deadline)
    pages = re.search(r"^Pages:\s+(\d+)", info, re.M)
    if not pages or not 1 <= int(pages[1]) <= MAX_PAGES or re.search(r"^Encrypted:\s+yes", info, re.M):
        raise FileError(f"PDF vượt {MAX_PAGES} trang, mã hóa hoặc không hợp lệ.")
    return int(pages[1])

def pdf_page_texts(source, count, work, deadline):
    """Một lần pdftotext cho cả tệp, tách theo \\f; lệch số trang thì đọc lại từng trang."""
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

def scanned_pages(texts):
    scanned = [index for index, text in enumerate(texts) if needs_ocr(text)]
    if len(scanned) > MAX_OCR_PAGES:
        raise FileError(f"PDF có {len(scanned)} trang ảnh scan cần nhận dạng chữ, vượt {MAX_OCR_PAGES} trang; anh/chị tách tệp hoặc gửi bản Word giúp em.")
    return set(scanned)

def extract(name, data, work, deadline):
    ext = safe_name(name)
    limit = size_limit(ext)
    if not data or len(data) > limit:
        raise FileError(size_error(limit))
    if ext in ("txt", "md"):
        try:
            return bounded_text(data.decode("utf-8-sig"))
        except UnicodeError:
            raise FileError("File chữ phải là UTF-8.") from None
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
        import shutil
        if not shutil.which('libreoffice'):
            raise FileError('Chưa có LibreOffice cục bộ để chuyển DOC; tệp gốc vẫn được giữ trong tác vụ.')
        command(["libreoffice", "-env:UserInstallation=file://" + str(work / "lo-profile"), "--headless", "--convert-to", "docx", "--outdir", str(work), str(source)], work, deadline)
        converted = work / "input.docx"
        if not converted.exists() or converted.stat().st_size > limit:
            raise FileError("Chưa chuyển được DOC sang DOCX.")
        return extract("input.docx", converted.read_bytes(), work, deadline)
    if ext == "pdf":
        if not data.startswith(b"%PDF-"):
            raise FileError("File không đúng định dạng PDF.")
        count = pdf_page_count(source, work, deadline)
        texts = pdf_page_texts(source, count, work, deadline)
        scanned = scanned_pages(texts)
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
                raise FileError("Văn bản vượt 2.000.000 ký tự; không tự cắt.")
        return bounded_text("\n\n".join(results))
    if ext in ("png", "jpg", "jpeg", "webp"):
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = 20000000
        try:
            with Image.open(source) as image:
                expected = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP"}[ext]
                if image.format != expected:
                    raise FileError("Nội dung ảnh không khớp loại file.")
                if image.width * image.height > 20000000 or getattr(image, "n_frames", 1) != 1:
                    raise FileError("Ảnh vượt 20 triệu điểm ảnh hoặc có nhiều khung.")
                image.convert("RGB").save(work / "image.png")
        except FileError:
            raise
        except Exception:
            raise FileError("Ảnh không hợp lệ hoặc quá lớn.") from None
        return bounded_text(ocr(work / "image.png", work, deadline))
    raise FileError("Loại file chưa đọc được.")

def ocr(path, work, deadline):
    return command(["tesseract", str(path), "stdout", "-l", "vie+eng", "--psm", "3"], work, deadline)

def xml_root(data):
    if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
        raise FileError('Office chứa XML không an toàn.')
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        raise FileError('Office có XML bị hỏng.') from None

def xlsx_sheets(data):
    """Excel giữ đúng bộ lọc của processor.py (chỉ lấy chữ, bỏ ô/cột trống, sheet ẩn, lược giữa có ghi chú)."""
    import processor as legacy
    try:
        text = legacy.xlsx_text(data)
    except legacy.FileError as error:
        raise FileError(str(error)) from None
    head, _, body = text.partition('\n\n## ')
    sheets = []
    for block in ('## ' + body).split('\n\n## ') if body else []:
        block = block[3:] if block.startswith('## ') else block
        name, _, rows = block.partition('\n')
        sheets.append((f'Sheet {name} · {rows.count(chr(10)) + 1 if rows else 0} dòng', rows))
    if sheets and head.startswith('['):
        label, rows = sheets[0]
        sheets[0] = (label, head + '\n' + rows)
    return sheets

def document_units(name, data, work, deadline, chunk_chars=60000):
    """Build readers without OCR execution. PDF pages are individually checkpointable."""
    ext = safe_name(name)
    if not data or len(data) > size_limit(ext):
        raise FileError(size_error(size_limit(ext)))
    if ext == 'zip':
        import processor as legacy
        units = []
        for index, (member, content) in enumerate(checked_zip(data)):
            child = work / str(index); child.mkdir(mode=0o700)
            member_name, member_ext = legacy.typed(PurePosixPath(member).name, content)

            def skipped(reason):
                return lambda reason=reason: ('[Tệp này chưa đọc được: ' + reason + ']', False)

            def legacy_reader(member_name=member_name, content=content, child=child):
                def read():
                    try:
                        return legacy.extract(member_name, content, child, deadline), False
                    except legacy.FileError as error:
                        if 'MẬT' in str(error):
                            raise FileError(str(error)) from None
                        return '[Tệp này chưa đọc được: ' + str(error) + ']', False
                return read
            # Một tệp con không đọc được không làm hỏng cả ZIP (v1.10.0); MẬT vẫn chặn cả gói.
            if member_ext in MIME:
                try:
                    for label, reader in document_units(member_name, content, child, deadline, chunk_chars):
                        units.append((f'{member} · {label}', reader))
                except FileError as error:
                    if 'MẬT' in str(error):
                        raise
                    units.append((f'{member} · bỏ qua', skipped(str(error))))
            elif member_ext in legacy.MIME:
                units.append((f'{member} · nội dung', legacy_reader()))
            else:
                kind = legacy.MEDIA.get(member_ext, ('other',))[0]
                units.append((f'{member} · bỏ qua', skipped(legacy.UNSUPPORTED_TEXT[kind])))
        return units
    if ext == 'pdf':
        if os.environ.get('FINE_FILE_SANDBOX') != '1':
            raise FileError('PDF/OCR phải chạy cục bộ trong vùng không có mạng.')
        if not data.startswith(b'%PDF-'):
            raise FileError('File không đúng định dạng PDF.')
        source = work / 'input.pdf'; source.write_bytes(data)
        count = pdf_page_count(source, work, deadline)
        # v1.13.0: chữ của cả tệp lấy một lần (400 trang trong vài giây); mỗi trang vẫn là một phần lưu tiến độ riêng.
        texts = pdf_page_texts(source, count, work, deadline)
        scanned = scanned_pages(texts)
        def page_reader(page):
            def read():
                text = texts[page - 1]
                used_ocr = (page - 1) in scanned
                if used_ocr:
                    # Detect a visible text-layer classification BEFORE OCR whenever available.
                    if classified(text):
                        raise FileError('Tài liệu có dấu MẬT bị chặn; không OCR tiếp.')
                    prefix = work / f'page-{page}'
                    command(['pdftoppm', '-f', str(page), '-l', str(page), '-singlefile', '-scale-to', '2400', '-png', str(source), str(prefix)], work, deadline)
                    text = ocr(prefix.with_suffix('.png'), work, deadline)
                return text, used_ocr
            return read
        return [(f'Trang {page}', page_reader(page)) for page in range(1, count + 1)]
    texts = []
    if ext == 'pptx':
        files = dict(checked_zip(data, office=True))
        slides = sorted((key for key in files if re.fullmatch(r'ppt/slides/slide\d+\.xml', key)),
                        key=lambda key: int(re.search(r'(\d+)\.xml$', key)[1]))
        if not slides or len(slides) > MAX_PAGES:
            raise FileError(f'PPTX không hợp lệ hoặc vượt {MAX_PAGES} slide.')
        for i, key in enumerate(slides):
            root = xml_root(files[key])
            text = '\n'.join(node.text or '' for node in root.iter('{http://schemas.openxmlformats.org/drawingml/2006/main}t'))
            texts.append((f'Slide {i + 1}', text))
    elif ext == 'xlsx':
        texts = xlsx_sheets(data)
    else:
        texts = [(name, extract(name, data, work, deadline))]
    units = []
    if sum(len(text) for _, text in texts) > MAX_TEXT:
        raise FileError('Tác vụ vượt 2.000.000 ký tự; không tự cắt.')
    for label, text in texts:
        if classified(text):
            raise FileError('Tài liệu có dấu MẬT bị chặn; không trả chữ hoặc tệp.')
        for index, offset in enumerate(range(0, max(1, len(text)), chunk_chars)):
            chunk = text[offset:offset + chunk_chars]
            units.append((f'{label} · phần {index + 1} · offset {offset}', lambda chunk=chunk: (chunk, False)))
    return units

def process(name, data):
    ext = safe_name(name)
    if not data or len(data) > size_limit(ext):
        raise FileError(size_error(size_limit(ext)))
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
            text = extract(PurePosixPath(member).name, content, folder, deadline)
            texts.append((member, text))
            listing.append({"name": member, "size": len(content), "chars": len(text)})
            if time.monotonic() > deadline:
                raise FileError("Xử lý file quá 120 giây.")
        combined = bounded_text("\n\n".join(f"# {member}\n\n{text}" for member, text in texts) if ext == "zip" else texts[0][1])
    # Archive stays one attachment: no silent truncation to the webhook's three-file limit.
    original = {"contentBase64": base64.b64encode(data).decode("ascii")} if len(data) <= MAX_FILE else {"originalOmitted": True}
    return {"fileName": name, "mimeType": MIME[ext], **original, "sizeBytes": len(data), "extractedText": combined, "processingState": "done", "memberCount": len(texts), **({"archive": True, "members": listing} if ext == "zip" else {})}

def main():
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise FileError("Yêu cầu vượt 45 MB.")
        request = json.loads(raw)
        name = request.get("fileName")
        safe_name(name)
        if len(sys.argv) > 1 and sys.argv[1] == "download":
            data = download(request.get("url", ""), limit=size_limit(safe_name(name)))
            result = {"contentBase64": base64.b64encode(data).decode("ascii"), "fileName": name}
        else:
            try:
                data = base64.b64decode(request.get("contentBase64", ""), validate=True)
            except Exception:
                raise FileError("Nội dung base64 không hợp lệ.") from None
            if os.environ.get('FINE_FILE_JOB_DIR') and os.environ.get('FINE_FILE_JOB_ID'):
                from file_jobs import Jobs
                jobs = Jobs(os.environ['FINE_FILE_JOB_DIR'])
                key = os.environ['FINE_FILE_JOB_ID']
                jobs.create(key, name, data)
                jobs.run(key, 'retry_failed')
                result = jobs.result(key)
            elif safe_name(name) in ('xlsx', 'pptx'):
                with tempfile.TemporaryDirectory(prefix='fine-zalo-') as directory:
                    units = document_units(name, data, Path(directory), time.monotonic() + TIMEOUT)
                    text = bounded_text('\n\n'.join(f'## {label}\n{reader()[0]}' for label, reader in units))
                original = {'contentBase64': base64.b64encode(data).decode('ascii')} if len(data) <= MAX_FILE else {'originalOmitted': True}
                result = {'ok': True, 'fileName': name, 'mimeType': MIME[safe_name(name)], **original, 'sizeBytes': len(data), 'extractedText': text, 'processingState': 'done'}
            else:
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
