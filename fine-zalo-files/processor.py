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
MAX_TOTAL = 20 * 1024 * 1024
MAX_FILES = 20
MAX_TEXT = 500000
MAX_PAGES = 80
MAX_RATIO = 100
TIMEOUT = 120
MIME = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xls": "application/vnd.ms-excel", "csv": "text/csv", "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation", "ppt": "application/vnd.ms-powerpoint", "doc": "application/msword", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "pdf": "application/pdf", "txt": "text/plain", "md": "text/markdown", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "zip": "application/zip"}
CDNS = ("zadn.vn", "zdn.vn", "zalo.me", "zaloapp.com")
# Verified Zalo file chain: file-stal-N.dlfl.vn -> file-stal-N.flchat.vn -> file-stal-N-aka-XX.dlmd.me.
# Only these exact file-host shapes are allowed; other subdomains of the same domains stay blocked.
FILE_CDN_HOST = re.compile(r"file-stal-[0-9]{1,3}(?:-aka-[a-z]{2,8})?\.(?:dlfl\.vn|flchat\.vn|dlmd\.me)")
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

def validate_url(value, resolver=socket.getaddrinfo):
    try:
        url = urllib.parse.urlsplit(value)
        host = (url.hostname or "").lower()
        allowed_host = bool(FILE_CDN_HOST.fullmatch(host)) or any(host == d or host.endswith("." + d) for d in CDNS)
        if url.scheme != "https" or url.username or url.password or url.port not in (None, 443) or url.fragment or not allowed_host:
            raise ValueError()
        addresses = list(dict.fromkeys(row[4][0] for row in resolver(host, 443, type=socket.SOCK_STREAM)))
        if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
            raise ValueError()
        return host, urllib.parse.urlunsplit(("", "", url.path or "/", url.query, "")), addresses[0]
    except Exception:
        raise FileError("Đường tải file không hợp lệ hoặc trỏ vào mạng nội bộ.") from None

def download(value, resolver=socket.getaddrinfo, connection_factory=http.client.HTTPSConnection):
    deadline = time.monotonic() + 30
    for _hop in range(MAX_REDIRECTS + 1):
        result = _download_once(value, resolver, connection_factory, deadline)
        if isinstance(result, bytes):
            return result
        # Each redirect target is validated again (HTTPS, exact CDN host, public pinned IP).
        value = urllib.parse.urljoin(value, result)
    raise FileError("Đường tải file chuyển hướng quá nhiều lần.")

def _download_once(value, resolver, connection_factory, deadline):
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
        if size is not None and (not size.isdecimal() or int(size) > MAX_FILE):
            raise FileError("File vượt 10 MiB hoặc có độ dài không hợp lệ.")
        if response.getheader("Content-Encoding", "identity") not in ("identity", ""):
            raise FileError("CDN trả dữ liệu nén HTTP không được hỗ trợ.")
        chunks, total = [], 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FileError("Tải file quá thời gian 30 giây.")
            if conn.sock:
                conn.sock.settimeout(remaining)
            chunk = response.read(min(65536, MAX_FILE + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE:
                raise FileError("File vượt 10 MiB.")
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
        if not entries or len(entries) > (500 if office else MAX_FILES):
            raise FileError("ZIP vượt giới hạn số file (20 file cho ZIP đính kèm).")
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
            if entry.file_size > MAX_FILE or total > MAX_TOTAL or entry.file_size > max(1, entry.compress_size) * MAX_RATIO:
                raise FileError("ZIP vượt dung lượng giải nén 20 MiB hoặc tỷ lệ nén 100 lần.")
            if not office:
                ext = safe_name(PurePosixPath(name).name)
                if ext == "zip":
                    raise FileError("Không xử lý ZIP lồng nhau.")
            # Bounded reads, CRC verification, no extraction to filesystem.
            with archive.open(entry) as stream:
                content = stream.read(MAX_FILE + 1)
            if len(content) != entry.file_size or len(content) > MAX_FILE:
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
        raise FileError("Văn bản vượt 500.000 ký tự; không tự cắt.")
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

def extract(name, data, work, deadline):
    ext = safe_name(name)
    if not data or len(data) > MAX_FILE:
        raise FileError("File rỗng hoặc vượt 10 MiB.")
    if ext in ("txt", "md", "csv"):
        try:
            return bounded_text(data.decode("utf-8-sig"))
        except UnicodeError:
            if ext == "csv":
                return bounded_text(data.decode("cp1258", errors="replace"))
            raise FileError("File chữ phải là UTF-8.") from None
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
        if not converted.exists() or converted.stat().st_size > MAX_FILE:
            raise FileError("Chưa chuyển được DOC sang DOCX.")
        return extract("input.docx", converted.read_bytes(), work, deadline)
    if ext in ("xls", "ppt"):
        if not data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
            raise FileError("File Office cũ không đúng định dạng.")
        target = "xlsx" if ext == "xls" else "pptx"
        command(["libreoffice", "-env:UserInstallation=file://" + str(work / "lo-profile"), "--headless", "--convert-to", target, "--outdir", str(work), str(source)], work, deadline)
        converted = work / ("input." + target)
        if not converted.exists() or converted.stat().st_size > MAX_FILE:
            raise FileError("Chưa chuyển được tệp Office cũ.")
        return extract("input." + target, converted.read_bytes(), work, deadline)
    if ext == "pdf":
        if not data.startswith(b"%PDF-"):
            raise FileError("File không đúng định dạng PDF.")
        info = command(["pdfinfo", str(source)], work, deadline)
        pages = re.search(r"^Pages:\s+(\d+)", info, re.M)
        if not pages or not 1 <= int(pages[1]) <= MAX_PAGES or re.search(r"^Encrypted:\s+yes", info, re.M):
            raise FileError("PDF vượt 80 trang, mã hóa hoặc không hợp lệ.")
        results = []
        for page in range(1, int(pages[1]) + 1):
            target = work / "page.txt"
            command(["pdftotext", "-f", str(page), "-l", str(page), "-layout", str(source), str(target)], work, deadline)
            if target.stat().st_size > MAX_FILE:
                raise FileError("Chữ PDF vượt giới hạn.")
            text = target.read_text("utf-8").strip()
            if len(re.sub(r"\s", "", text)) < 25:
                command(["pdftoppm", "-f", str(page), "-l", str(page), "-singlefile", "-scale-to", "2400", "-png", str(source), str(work / "page")], work, deadline)
                text = ocr(work / "page.png", work, deadline)
            results.append(text)
            if classified(text):
                raise FileError("Tài liệu có dấu MẬT bị chặn; không gửi chữ hoặc file cho FINE.")
            if len("\n\n".join(results)) > MAX_TEXT:
                raise FileError("Văn bản vượt 500.000 ký tự; không tự cắt.")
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

def process(name, data):
    ext = safe_name(name)
    if not data or len(data) > MAX_FILE:
        raise FileError("File rỗng hoặc vượt 10 MiB.")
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
    return {"fileName": name, "mimeType": MIME[ext], "contentBase64": base64.b64encode(data).decode("ascii"), "extractedText": combined, "processingState": "done", "memberCount": len(texts), **({"archive": True, "members": listing} if ext == "zip" else {})}

def main():
    try:
        raw = sys.stdin.buffer.read(15000001)
        if len(raw) > 15000000:
            raise FileError("Yêu cầu vượt 15 MB.")
        request = json.loads(raw)
        name = request.get("fileName")
        safe_name(name)
        if len(sys.argv) > 1 and sys.argv[1] == "download":
            data = download(request.get("url", ""))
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