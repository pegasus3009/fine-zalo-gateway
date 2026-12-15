import base64
import hashlib
import os
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

import google_drive as g
import processor as p

PUBLIC = lambda *a, **k: [(2, 1, 6, "", ("142.250.1.1", 443))]


class FakeResponse:
    def __init__(self, status, headers=None, body=b""):
        self.status, self.headers, self.body = status, headers or {}, body
    def getheader(self, name, default=None):
        for key, value in self.headers.items():
            if key.lower() == name.lower():
                return value
        return default
    def read(self, size):
        chunk, self.body = self.body[:size], self.body[size:]
        return chunk


def factory(responses, seen):
    class Conn:
        sock = None
        def __init__(self, host, timeout=30, context=None):
            self.host = host
        def request(self, method, path, headers=None):
            seen.append((self.host, path))
        def getresponse(self):
            return responses.pop(0)
        def close(self):
            pass
    return Conn


class DriveTargetTests(unittest.TestCase):
    def test_file_view_link(self):
        url, ext, file_id = g.target("https://drive.google.com/file/d/1j1T2gvl6LAaIRuGyFTjufot6Izfa30cZ/view?usp=sharing")
        self.assertEqual(file_id, "1j1T2gvl6LAaIRuGyFTjufot6Izfa30cZ")
        self.assertTrue(url.startswith("https://drive.usercontent.google.com/download?id=1j1T2gvl6LAaIRuGyFTjufot6Izfa30cZ"))
        self.assertEqual(ext, "")

    def test_open_and_uc_links(self):
        for link in ("https://drive.google.com/open?id=ABCDEFGHIJK123", "https://drive.google.com/uc?id=ABCDEFGHIJK123&export=download"):
            self.assertEqual(g.target(link)[2], "ABCDEFGHIJK123")

    def test_docs_export(self):
        self.assertEqual(g.target("https://docs.google.com/document/d/ABCDEFGHIJK123/edit")[:2], ("https://docs.google.com/document/d/ABCDEFGHIJK123/export?format=docx", "docx"))
        self.assertEqual(g.target("https://docs.google.com/spreadsheets/d/ABCDEFGHIJK123/edit#gid=0")[1], "xlsx")
        self.assertEqual(g.target("https://docs.google.com/presentation/d/ABCDEFGHIJK123/edit")[1], "pptx")

    def test_rejects_other_hosts_folders_and_http(self):
        for link in ("http://drive.google.com/file/d/ABCDEFGHIJK123/view", "https://evil.com/file/d/ABCDEFGHIJK123",
                     "https://drive.google.com.evil.com/file/d/ABCDEFGHIJK123", "https://drive.google.com/drive/folders/ABCDEFGHIJK123",
                     "https://u:p@drive.google.com/file/d/ABCDEFGHIJK123/view", "https://drive.google.com:8443/file/d/ABCDEFGHIJK123/view"):
            with self.subTest(link=link), self.assertRaises(p.FileError):
                g.target(link)

    def test_disposition_names(self):
        self.assertEqual(g.disposition_name("attachment; filename*=UTF-8''Lu%E1%BA%ADt%20%C4%90%E1%BA%A5t%20%C4%91ai.pdf"), "Luật Đất đai.pdf")
        unsafe = g.disposition_name('attachment; filename="../../etc/passwd"')
        self.assertNotIn("/", unsafe)
        self.assertFalse(unsafe.startswith("."))
        self.assertEqual(g.disposition_name(None), "")


class DriveFetchTests(unittest.TestCase):
    def test_follows_google_redirect_and_names_file(self):
        seen = []
        responses = [FakeResponse(303, {"Location": "https://doc-0s-1c-docs.googleusercontent.com/docs/x?e=download"}),
                     FakeResponse(200, {"Content-Type": "application/pdf", "Content-Length": "13", "Content-Disposition": "attachment; filename*=UTF-8''Lu%E1%BA%ADt.pdf"}, b"%PDF-1.4 abcd")]
        name, data = g.fetch("https://drive.google.com/file/d/ABCDEFGHIJK123/view", resolver=PUBLIC, connection_factory=factory(responses, seen))
        self.assertEqual(name, "Luật.pdf")
        self.assertEqual(data, b"%PDF-1.4 abcd")
        self.assertEqual([h for h, _ in seen], ["drive.usercontent.google.com", "doc-0s-1c-docs.googleusercontent.com"])

    def test_private_link_html_and_login_redirect(self):
        for response in (FakeResponse(200, {"Content-Type": "text/html; charset=utf-8"}, b"<html>"),
                         FakeResponse(302, {"Location": "https://accounts.google.com/ServiceLogin?x"}),
                         FakeResponse(403, {})):
            with self.subTest(status=response.status), self.assertRaises(p.FileError) as ctx:
                g.fetch("https://drive.google.com/file/d/ABCDEFGHIJK123/view", resolver=PUBLIC, connection_factory=factory([response], []))
            self.assertIn("công khai", str(ctx.exception))

    def test_redirect_to_foreign_host_blocked(self):
        with self.assertRaises(p.FileError) as ctx:
            g.fetch("https://drive.google.com/file/d/ABCDEFGHIJK123/view", resolver=PUBLIC,
                    connection_factory=factory([FakeResponse(302, {"Location": "https://evil.example.com/x"})], []))
        self.assertIn("evil.example.com", str(ctx.exception))

    def test_private_ip_blocked(self):
        with self.assertRaises(p.FileError):
            g.fetch("https://drive.google.com/file/d/ABCDEFGHIJK123/view", resolver=lambda *a, **k: [(2, 1, 6, "", ("10.0.0.2", 443))],
                    connection_factory=factory([], []))

    def test_size_limit(self):
        big = FakeResponse(200, {"Content-Type": "application/pdf", "Content-Length": str(p.MAX_DOC + 1)}, b"")
        with self.assertRaises(p.FileError) as ctx:
            g.fetch("https://drive.google.com/file/d/ABCDEFGHIJK123/view", resolver=PUBLIC, connection_factory=factory([big], []))
        self.assertIn("30 MiB", str(ctx.exception))

    def test_docs_export_gets_extension(self):
        docx = FakeResponse(200, {"Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}, b"PK\x03\x04rest")
        name, _ = g.fetch("https://docs.google.com/document/d/ABCDEFGHIJK123/edit", resolver=PUBLIC, connection_factory=factory([docx], []))
        self.assertTrue(name.endswith(".docx"))


class SizeLimitTests(unittest.TestCase):
    def test_limits_by_type(self):
        self.assertEqual(p.size_limit("pdf"), 30 * 1024 * 1024)
        self.assertEqual(p.size_limit("docx"), 30 * 1024 * 1024)
        self.assertEqual(p.size_limit("png"), 10 * 1024 * 1024)
        self.assertEqual(p.size_limit("zip"), 10 * 1024 * 1024)

    def test_big_document_returns_text_without_original(self):
        html = b"<html><script>" + b"x" * (11 * 1024 * 1024) + b"</script><p>Xin ch\xc3\xa0o</p></html>"
        result = p.process("bao-cao.html", html)
        self.assertNotIn("contentBase64", result)
        self.assertTrue(result["originalOmitted"])
        self.assertEqual(result["sizeBytes"], len(html))
        self.assertIn("Xin chào", result["extractedText"])

    def test_small_document_keeps_original(self):
        result = p.process("a.txt", "Nội dung".encode())
        self.assertEqual(base64.b64decode(result["contentBase64"]), "Nội dung".encode())

    def test_big_image_still_limited(self):
        with self.assertRaises(p.FileError) as ctx:
            p.process("anh.png", b"\x89PNG" + b"0" * (11 * 1024 * 1024))
        self.assertIn("10 MiB", str(ctx.exception))

    def test_download_limit_parameter(self):
        body = b"%PDF-" + b"0" * (11 * 1024 * 1024)
        response = FakeResponse(200, {"Content-Length": str(len(body))}, body)
        data = p.download("https://file-stal-1.dlfl.vn/a.pdf", resolver=PUBLIC, connection_factory=factory([response], []), limit=p.MAX_DOC)
        self.assertEqual(len(data), len(body))


class StreamResponse:
    """CDN giả sinh dữ liệu theo khối, không giữ cả tệp trong bộ nhớ."""
    def __init__(self, total, headers=None, status=200):
        self.status, self.headers, self.left = status, headers or {}, total
        self.sha = hashlib.sha256()
    getheader = FakeResponse.getheader
    def read(self, size):
        n = min(size, self.left)
        self.left -= n
        chunk = b"a" * n
        self.sha.update(chunk)
        return chunk


class DownloadToTests(unittest.TestCase):
    URL = "https://file-stal-1.dlfl.vn/a.bin"

    def test_download_to_streams_without_buffering(self):
        total = p.MAX_INGEST
        response = StreamResponse(total, {"Content-Length": str(total)})
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "a.bin"
            tracemalloc.start()
            try:
                size, digest = p.download_to(self.URL, dest, resolver=PUBLIC, connection_factory=factory([response], []))
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertLess(peak, 50 * 1024 * 1024)
            self.assertEqual(size, 104857600)
            self.assertEqual(digest, response.sha.hexdigest())
            self.assertEqual(dest.stat().st_size, total)
            self.assertFalse(dest.with_suffix(".part").exists())

    def test_download_to_rejects_content_length_over_limit(self):
        response = StreamResponse(10, {"Content-Length": "104857601"})
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "a.bin"
            with self.assertRaises(p.FileError) as ctx:
                p.download_to(self.URL, dest, resolver=PUBLIC, connection_factory=factory([response], []))
            self.assertIn("vượt 100 MB", str(ctx.exception))
            self.assertFalse(dest.exists() or dest.with_suffix(".part").exists())

    def test_download_to_rejects_stream_over_limit_without_length(self):
        response = StreamResponse(101 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "a.bin"
            with self.assertRaises(p.FileError) as ctx:
                p.download_to(self.URL, dest, resolver=PUBLIC, connection_factory=factory([response], []))
            self.assertIn("vượt 100 MB", str(ctx.exception))
            self.assertFalse(dest.exists() or dest.with_suffix(".part").exists())

    def test_download_to_reports_disk_write_error_as_disk_full(self):
        response = StreamResponse(1000, {"Content-Length": "1000"})
        real_fdopen = os.fdopen

        class FullDisk:
            def __init__(self, handle):
                self.handle = handle
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                self.handle.close()
            def write(self, chunk):
                raise OSError(28, "No space left on device")

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "a.bin"
            with patch("processor.os.fdopen", lambda fd, mode: FullDisk(real_fdopen(fd, mode))):
                with self.assertRaises(p.FileError) as ctx:
                    p.download_to(self.URL, dest, resolver=PUBLIC, connection_factory=factory([response], []))
            self.assertEqual(str(ctx.exception), "Đĩa đầy hoặc không ghi được tệp tải về.")
            self.assertFalse(dest.exists() or dest.with_suffix(".part").exists())

    def test_download_to_keeps_host_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(p.FileError) as ctx:
                p.download_to("https://evil.example/a.bin", Path(tmp) / "a.bin", resolver=PUBLIC, connection_factory=factory([], []))
            with self.assertRaises(p.FileError) as ref:
                p.download("https://evil.example/a.bin", resolver=PUBLIC, connection_factory=factory([], []))
            self.assertEqual(str(ctx.exception), str(ref.exception))


class PdfPagesTests(unittest.TestCase):
    def test_split_form_feed(self):
        import tempfile, pathlib
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            work = pathlib.Path(tmp)
            def fake(args, cwd, deadline, output=None):
                pathlib.Path(args[-1]).write_text("Trang 1\fTrang 2\f\fTrang 4\f", "utf-8")
                return ""
            with patch.object(p, "command", fake):
                texts = p.pdf_page_texts(work / "x.pdf", 4, work, 0)
        self.assertEqual(texts, ["Trang 1", "Trang 2", "", "Trang 4"])
        self.assertTrue(p.needs_ocr(texts[2]))
        self.assertFalse(p.needs_ocr("Điều 1. Phạm vi điều chỉnh của luật đất đai"))


if __name__ == "__main__":
    unittest.main()
