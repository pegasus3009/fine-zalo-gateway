"""v1.13.0: tải tệp từ link Google Drive/Docs CÔNG KHAI ("Bất kỳ ai có đường liên kết").

Chỉ đi tới máy chủ Google cố định, HTTPS, IP công khai được ghim như bộ tải Zalo. Không cookie, không khóa,
không đăng nhập: link riêng tư trả trang HTML đăng nhập và bị báo lỗi rõ ràng, không đoán nội dung.
"""
import http.client
import ipaddress
import re
import socket
import ssl
import time
import urllib.parse

import processor as p

FILE_ID = r"[A-Za-z0-9_-]{10,120}"
ENTRY_HOSTS = ("drive.google.com", "docs.google.com")
# Đích tải thật của Google: drive.usercontent.google.com và các máy chủ *.googleusercontent.com.
DOWNLOAD_HOSTS = ("drive.google.com", "docs.google.com", "drive.usercontent.google.com")
MAX_HOPS = 6
EXPORTS = {"document": ("docx", "Google Docs"), "spreadsheets": ("xlsx", "Google Sheets"), "presentation": ("pptx", "Google Slides")}
NOT_PUBLIC = "Link Google Drive chưa mở công khai hoặc không còn tồn tại. Anh/chị bấm Chia sẻ, chọn \"Bất kỳ ai có đường liên kết\" rồi gửi lại link giúp em."


def host_ok(host):
    return host in DOWNLOAD_HOSTS or host.endswith(".googleusercontent.com")


def target(url):
    """Link người dùng gửi -> (đường tải trực tiếp, đuôi dự kiến, mã tệp). Chỉ nhận link tệp, không nhận thư mục."""
    try:
        parts = urllib.parse.urlsplit(str(url).strip())
    except ValueError:
        raise p.FileError("Link Google Drive không hợp lệ.") from None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in ENTRY_HOSTS or parts.username or parts.password or parts.port not in (None, 443):
        raise p.FileError("Chỉ đọc được link https://drive.google.com/… hoặc https://docs.google.com/… công khai.")
    path = parts.path
    query = urllib.parse.parse_qs(parts.query)
    if re.match(r"^/drive/(?:u/\d+/)?folders/", path):
        raise p.FileError("Link thư mục Google Drive chưa đọc được; anh/chị gửi link của từng tệp giúp em.")
    if host == "docs.google.com":
        match = re.match(rf"^/(document|spreadsheets|presentation)/d/({FILE_ID})(?:/|$)", path)
        if match:
            kind, file_id = match[1], match[2]
            ext = EXPORTS[kind][0]
            return f"https://docs.google.com/{kind}/d/{file_id}/export?format={ext}", ext, file_id
        raise p.FileError("Link Google Docs chưa đúng dạng tài liệu, bảng tính hoặc trình chiếu.")
    match = re.match(rf"^/file/d/({FILE_ID})(?:/|$)", path)
    file_id = match[1] if match else None
    if not file_id and path in ("/open", "/uc"):
        ids = query.get("id") or []
        file_id = ids[0] if ids and re.fullmatch(FILE_ID, ids[0]) else None
    if not file_id:
        raise p.FileError("Không tìm thấy mã tệp trong link Google Drive.")
    return f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t", "", file_id


def pinned(url, resolver):
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or parts.password or parts.port not in (None, 443) or not host_ok(host):
        raise p.FileError(f"Google chuyển hướng tới máy chủ không được phép (máy chủ: {re.sub(r'[^a-z0-9.-]', '', host)[:80] or 'không rõ'}).")
    try:
        addresses = list(dict.fromkeys(row[4][0] for row in resolver(host, 443, type=socket.SOCK_STREAM)))
    except OSError:
        raise p.FileError("Không phân giải được máy chủ Google.") from None
    if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
        raise p.FileError("Máy chủ Google trỏ vào mạng nội bộ; không tải.")
    return host, urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, "")), addresses[0]


def disposition_name(value):
    """Tên tệp từ Content-Disposition (ưu tiên filename*=UTF-8''…), đã làm sạch; "" nếu không có."""
    if not value:
        return ""
    star = re.search(r"filename\*\s*=\s*([A-Za-z0-9_-]+)''([^;]+)", value)
    if star:
        try:
            name = urllib.parse.unquote(star[2].strip().strip('"'), encoding=star[1] or "utf-8", errors="strict")
        except (LookupError, UnicodeError):
            name = ""
    else:
        plain = re.search(r'filename\s*=\s*"([^"]*)"', value) or re.search(r"filename\s*=\s*([^;]+)", value)
        name = plain[1].strip() if plain else ""
        try:
            # Google đôi khi gửi UTF-8 thô trong header (http.client đọc thành latin-1).
            name = name.encode("latin-1").decode("utf-8")
        except (UnicodeError, ValueError):
            pass
    name = re.sub(r"[\\/:\x00-\x1f]+", "-", name).strip(" .")[:170]
    return name


def fetch(url, resolver=socket.getaddrinfo, connection_factory=http.client.HTTPSConnection, limit=p.MAX_DOC):
    """Trả (tên tệp, bytes). Lỗi luôn là FileError có câu nói rõ cho chủ."""
    current, ext, file_id = target(url)
    deadline = time.monotonic() + p.DOWNLOAD_SECONDS
    for _hop in range(MAX_HOPS + 1):
        host, path, address = pinned(current, resolver)
        conn = connection_factory(host, timeout=30, context=ssl.create_default_context())
        # TLS vẫn kiểm đúng tên máy chủ Google; kết nối TCP dùng IP đã kiểm.
        conn._create_connection = lambda _target, timeout=30, source_address=None, address=address: socket.create_connection((address, 443), timeout, source_address)
        try:
            conn.request("GET", path, headers={"Accept": "*/*", "Accept-Encoding": "identity", "User-Agent": "FINE-Zalo-Gateway/1.13"})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location or len(location) > 4096:
                    raise p.FileError("Google chuyển hướng không hợp lệ.")
                if re.match(r"^https://accounts\.google\.com/", urllib.parse.urljoin(current, location)):
                    raise p.FileError(NOT_PUBLIC)
                current = urllib.parse.urljoin(current, location)
                continue
            if response.status in (401, 403, 404):
                raise p.FileError(NOT_PUBLIC)
            if response.status != 200:
                raise p.FileError(f"Google chưa cho tải tệp (mã {response.status}); anh/chị thử lại sau hoặc gửi thẳng tệp.")
            content_type = (response.getheader("Content-Type") or "").lower()
            if content_type.startswith("text/html"):
                # Trang đăng nhập, trang "không có quyền" hoặc trang cảnh báo của Google: không phải tệp.
                raise p.FileError(NOT_PUBLIC)
            size = response.getheader("Content-Length")
            if size is not None and (not size.isdecimal() or int(size) > limit):
                raise p.FileError(f"Tệp trên Google Drive vượt {limit // (1024 * 1024)} MiB; anh/chị tách tệp giúp em.")
            if response.getheader("Content-Encoding", "identity") not in ("identity", ""):
                raise p.FileError("Google trả dữ liệu nén HTTP không được hỗ trợ.")
            chunks, total = [], 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise p.FileError(f"Tải từ Google Drive quá {p.DOWNLOAD_SECONDS} giây.")
                if conn.sock:
                    conn.sock.settimeout(remaining)
                chunk = response.read(min(65536, limit + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise p.FileError(f"Tệp trên Google Drive vượt {limit // (1024 * 1024)} MiB; anh/chị tách tệp giúp em.")
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data or size is not None and len(data) != int(size):
                raise p.FileError("Tải từ Google Drive chưa đầy đủ hoặc tệp rỗng.")
            if data.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
                raise p.FileError(NOT_PUBLIC)
            return file_name(disposition_name(response.getheader("Content-Disposition")), data, ext, file_id), data
        except p.FileError:
            raise
        except Exception:
            raise p.FileError("Không tải được tệp từ Google Drive; không tự thử lại.") from None
        finally:
            conn.close()
    raise p.FileError("Google chuyển hướng quá nhiều lần.")


def file_name(name, data, ext, file_id):
    """Giữ tên thật khi có; thiếu hoặc sai đuôi thì đặt theo loại nhận ra từ byte đầu."""
    if not name:
        name = f"google-drive-{file_id[:10]}"
    if ext and not name.lower().endswith("." + ext):
        name = f"{name[:165]}.{ext}"
    typed, _ = p.typed(p.name_ok(name[:180]), data)
    return typed
