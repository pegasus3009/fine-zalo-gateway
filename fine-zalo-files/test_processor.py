import io
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import processor as p

def archive(entries, compression=zipfile.ZIP_STORED):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=compression) as z:
        for name, content in entries:
            z.writestr(name, content)
    return data.getvalue()

def resolve_public(*args, **kwargs):
    return [(2, 1, 6, "", ("8.8.8.8", 443))]

class DownloadTests(unittest.TestCase):
    def test_private_or_mixed_dns_and_non_cdn_rejected(self):
        for url in ["http://file.zadn.vn/a", "https://127.0.0.1/a", "https://evil.test/a", "https://zadn.vn.evil.test/a", "https://user:pass@zadn.vn/a", "https://zadn.vn:444/a"]:
            with self.assertRaises(p.FileError): p.validate_url(url, resolve_public)
        with self.assertRaises(p.FileError): p.validate_url("https://zadn.vn/a", lambda *a, **kw: [(2, 1, 6, "", ("127.0.0.1", 443)), (2, 1, 6, "", ("8.8.8.8", 443))])

    def test_tls_host_and_validated_ip_are_separate(self):
        self.assertEqual(p.validate_url("https://file.zadn.vn/a?token=private", resolve_public), ("file.zadn.vn", "/a?token=private", "8.8.8.8"))

    def connection(self, status=200, body=b"abc", length=None):
        class Response:
            def __init__(self): self.status = status; self.stream = io.BytesIO(body)
            def getheader(self, name, default=None): return str(length) if name == "Content-Length" and length is not None else default
            def read(self, limit): return self.stream.read(limit)
        class Connection:
            sock = None
            def __init__(self, *a, **kw): pass
            def request(self, *a, **kw): pass
            def getresponse(self): return Response()
            def close(self): pass
        return Connection

    def test_actual_streaming_and_incomplete_body(self):
        self.assertEqual(p.download("https://zadn.vn/a", resolve_public, self.connection(length=3)), b"abc")
        with self.assertRaises(p.FileError): p.download("https://zadn.vn/a", resolve_public, self.connection(length=4))

    def test_redirect_and_limit_before_and_during_stream(self):
        for connection in [self.connection(status=302), self.connection(length=p.MAX_FILE + 1), self.connection(body=b"x" * (p.MAX_FILE + 1))]:
            with self.assertRaises(p.FileError): p.download("https://zadn.vn/a", resolve_public, connection)

class ZipTests(unittest.TestCase):
    def test_all_members_are_read_and_keep_archive_original(self):
        data = archive([("folder/a.txt", "Báo cáo thứ nhất".encode()), ("b.md", "Ghi chú thứ hai".encode())])
        result = p.process("hop.zip", data)
        self.assertEqual(result["memberCount"], 2)
        self.assertIn("Báo cáo thứ nhất", result["extractedText"])
        self.assertIn("Ghi chú thứ hai", result["extractedText"])
        self.assertEqual(__import__("base64").b64decode(result["contentBase64"]), data)

    def test_traversal_absolute_windows_duplicate_symlink_and_nested_rejected(self):
        for name in ["../a.txt", "/a.txt", "C:/a.txt", "foo\\a.txt", "./a.txt", "a:evil.txt", "inner.zip", "run.exe"]:
            with self.assertRaises(p.FileError): p.checked_zip(archive([(name, b"abc")]))
        with self.assertRaises(p.FileError): p.checked_zip(archive([("a.txt", b"one"), ("A.txt", b"two")]))
        info = zipfile.ZipInfo("link.txt"); info.create_system = 3; info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with self.assertRaises(p.FileError): p.checked_zip(archive([(info, b"/etc/passwd")]))

    def test_file_count_ratio_and_total_limits(self):
        with self.assertRaises(p.FileError): p.checked_zip(archive([(f"{i}.txt", b"a") for i in range(21)]))
        with self.assertRaises(p.FileError): p.checked_zip(archive([("bomb.txt", b"a" * 100000)], zipfile.ZIP_DEFLATED))
        with self.assertRaises(p.FileError): p.checked_zip(archive([("a.txt", b"a" * p.MAX_FILE), ("b.txt", b"b" * p.MAX_FILE), ("c.txt", b"c")]))

    def test_bad_crc_and_encrypted_flag(self):
        data = bytearray(archive([("a.txt", b"UNIQUE_PAYLOAD")]))
        pos = data.index(b"UNIQUE_PAYLOAD"); data[pos] ^= 1
        with self.assertRaises(p.FileError): p.checked_zip(bytes(data))
        encrypted = bytearray(archive([("a.txt", b"abc")]))
        central = encrypted.index(b"PK\x01\x02"); encrypted[central + 8] |= 1
        with self.assertRaises(p.FileError): p.checked_zip(bytes(encrypted))

    def test_classified_member_blocks_entire_archive(self):
        data = archive([("a.txt", "Bản công khai".encode()), ("b.txt", "MẬT\nHồ sơ".encode())])
        with self.assertRaises(p.FileError): p.process("hop.zip", data)

class ReaderTests(unittest.TestCase):
    def test_docx_utf8_secret_and_size_rules(self):
        xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Chỉ đạo công việc tuần tới</w:t></w:r></w:p></w:body></w:document>'.encode()
        result = p.process("a.docx", archive([("word/document.xml", xml)]))
        self.assertEqual(result["extractedText"], "Chỉ đạo công việc tuần tới")
        with self.assertRaises(p.FileError): p.process("a.docx", archive([("word/document.xml", b'<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]>')]))
        with self.assertRaises(p.FileError): p.process("a.txt", b"x" * 500001)
        with self.assertRaises(p.FileError): p.process("a.txt", b"\xff")
        with self.assertRaises(p.FileError): p.process("a.txt", ("x\n" * 3000 + "TỐI MẬT\nHồ sơ").encode())
        with self.assertRaises(p.FileError): p.process("a.pdf", b"bad")

    def test_native_processing_requires_network_disabled_sandbox(self):
        with patch.dict(os.environ, {"FINE_FILE_SANDBOX": "0"}):
            with self.assertRaises(p.FileError): p.process("a.png", b"abc")

    def test_timeout_is_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(p.FileError): p.command(["true"], Path(directory), 0)

class LocalOCRTests(unittest.TestCase):
    """Use only generated public fixtures, never customer documents or sessions."""
    def image(self):
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new("RGB", (1800, 420), "white")
        draw = ImageDraw.Draw(image); font = ImageFont.truetype("DejaVuSans.ttf", 52)
        draw.text((40, 70), "BÁO CÁO CÔNG VIỆC TUẦN NÀY", font=font, fill="black")
        draw.text((40, 160), "Cộng hòa xã hội chủ nghĩa Việt Nam", font=font, fill="black")
        return image

    def test_actual_vietnamese_image_ocr(self):
        out = io.BytesIO(); self.image().save(out, format="PNG")
        with patch.dict(os.environ, {"FINE_FILE_SANDBOX": "1"}): result = p.process("ocr.png", out.getvalue())
        self.assertIn("BÁO CÁO", result["extractedText"])
        self.assertIn("Việt Nam", result["extractedText"])

    def test_actual_mixed_pdf_keeps_text_and_scan(self):
        from reportlab.pdfgen import canvas
        from reportlab.lib.utils import ImageReader
        out = io.BytesIO(); pdf = canvas.Canvas(out, pagesize=(900, 650))
        pdf.drawString(30, 600, "This is the complete text layer on the first page."); pdf.showPage()
        pdf.drawImage(ImageReader(self.image()), 20, 250, width=860, height=200); pdf.showPage(); pdf.save()
        with patch.dict(os.environ, {"FINE_FILE_SANDBOX": "1"}): result = p.process("mixed.pdf", out.getvalue())
        self.assertIn("complete text layer", result["extractedText"])
        self.assertIn("BÁO CÁO", result["extractedText"])

    def test_actual_old_word_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "sample.rtf").write_text(r"{\rtf1\ansi FineAI local old Word conversion test.}")
            p.command(["libreoffice", "-env:UserInstallation=file://" + str(work / "profile"), "--headless", "--convert-to", "doc:MS Word 97", "--outdir", str(work), str(work / "sample.rtf")], work, __import__("time").monotonic() + 30)
            with patch.dict(os.environ, {"FINE_FILE_SANDBOX": "1"}): result = p.process("sample.doc", (work / "sample.doc").read_bytes())
            self.assertIn("FineAI local old Word conversion test.", result["extractedText"])

    def test_pdf_81_pages_is_rejected_before_processing(self):
        from reportlab.pdfgen import canvas
        out = io.BytesIO(); pdf = canvas.Canvas(out)
        for _ in range(81): pdf.drawString(20, 20, "Page text"); pdf.showPage()
        pdf.save()
        with patch.dict(os.environ, {"FINE_FILE_SANDBOX": "1"}):
            with self.assertRaises(p.FileError): p.process("too-many.pdf", out.getvalue())

if __name__ == "__main__": unittest.main()