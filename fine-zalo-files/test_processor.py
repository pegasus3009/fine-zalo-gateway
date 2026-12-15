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
    def test_observed_zalo_file_cdn_can_download(self):
        url = "https://file-stal-1.dlfl.vn/attachment/report.pdf"
        self.assertEqual(p.validate_url(url, resolve_public), ("file-stal-1.dlfl.vn", "/attachment/report.pdf", "8.8.8.8"))
        self.assertEqual(p.download(url, resolve_public, self.connection(body=b"pdf", length=3)), b"pdf")

    def test_other_numbered_zalo_file_nodes_are_allowed(self):
        # Hosts rejected in FINE logs 06-12/12/2026 that belong to the same Zalo file domains.
        for host in ["fg40.dlfl.vn", "fg41.dlfl.vn", "do37.dlfl.vn", "video-stal-29.dlmd.me", "video-stal-44.dlmd.me", "file-stal-1-aka-jpt.dlmd.me", "do37.flchat.vn"]:
            with self.subTest(host=host):
                self.assertEqual(p.validate_url(f"https://{host}/a.pdf", resolve_public)[0], host)
        for host in ["www.dlfl.vn", "api.dlfl.vn", "1.dlfl.vn", "a.do37.dlfl.vn", "do37.dlfl.vn.evil.test", "do37-dlfl.vn", "evilfile-stal-1.dlfl.vn", "do1234.dlfl.vn", "do37.dlfl.com"]:
            with self.subTest(host=host), self.assertRaises(p.FileError):
                p.validate_url(f"https://{host}/a.pdf", resolve_public)
        with self.assertRaises(p.FileError):
            p.validate_url("http://do37.dlfl.vn/a.pdf", resolve_public)
        with self.assertRaises(p.FileError):
            p.validate_url("https://do37.dlfl.vn/a.pdf", lambda *a, **kw: [(2, 1, 6, "", ("10.0.0.5", 443))])
        conn, seen = self.chain([(301, "https://do37.flchat.vn/a", b""), (302, "https://evil.test/a", b"")])
        with self.assertRaises(p.FileError):
            p.download("https://do37.dlfl.vn/a", resolve_public, conn)
        self.assertEqual(seen, ["do37.dlfl.vn", "do37.flchat.vn"])

    def test_new_file_cdn_keeps_network_and_host_boundaries(self):
        for host in ["dlfl.vn", "other.dlfl.vn", "file-stal-1.dlfl.vn.evil.test", "evilfile-stal-1.dlfl.vn", "flchat.vn", "api.flchat.vn", "file-stal-1.dlmd.me.evil.test", "x.dlmd.me"]:
            with self.subTest(host=host), self.assertRaises(p.FileError):
                p.validate_url(f"https://{host}/file.pdf", resolve_public)
        for ip in ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "fd00::1"]:
            with self.subTest(ip=ip), self.assertRaises(p.FileError):
                p.validate_url("https://file-stal-1.dlfl.vn/file.pdf", lambda *a, **kw: [(2, 1, 6, "", (ip, 443)), *resolve_public()])
        for url in ["http://file-stal-1.dlfl.vn/a", "https://user:pass@file-stal-1.dlfl.vn/a", "https://file-stal-1.dlfl.vn:444/a"]:
            with self.subTest(url=url), self.assertRaises(p.FileError):
                p.validate_url(url, resolve_public)
        with self.assertRaises(p.FileError):
            p.download("https://file-stal-1.dlfl.vn/a", resolve_public, self.connection(status=302))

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

    def chain(self, responses):
        seen = []
        class Response:
            def __init__(self, status, location, body): self.status = status; self.location = location; self.stream = io.BytesIO(body)
            def getheader(self, name, default=None):
                if name == "Location": return self.location or default
                if name == "Content-Length" and self.status == 200: return str(len(self.stream.getvalue()))
                return default
            def read(self, limit): return self.stream.read(limit)
        class Connection:
            sock = None
            def __init__(self, host, **kw): seen.append(host); self.response = Response(*responses[len(seen) - 1])
            def request(self, *a, **kw): pass
            def getresponse(self): return self.response
            def close(self): pass
        return Connection, seen

    def test_observed_zalo_redirect_chain_is_followed_and_revalidated(self):
        conn, seen = self.chain([(301, "https://file-stal-1.flchat.vn/gr/a/b", b""), (302, "https://file-stal-1-aka-jpt.dlmd.me/gr/a/b", b""), (200, None, b"%PDF-1")])
        self.assertEqual(p.download("https://file-stal-1.dlfl.vn/gr/a/b", resolve_public, conn), b"%PDF-1")
        self.assertEqual(seen, ["file-stal-1.dlfl.vn", "file-stal-1.flchat.vn", "file-stal-1-aka-jpt.dlmd.me"])

    def test_redirect_to_foreign_host_private_ip_http_or_loop_is_rejected(self):
        for target in ["https://evil.test/a", "http://file-stal-1.flchat.vn/a", "https://127.0.0.1/a"]:
            conn, _ = self.chain([(302, target, b""), (200, None, b"x")])
            with self.subTest(target=target), self.assertRaises(p.FileError): p.download("https://file-stal-1.dlfl.vn/a", resolve_public, conn)
        private = lambda host, *a, **kw: [(2, 1, 6, "", ("10.0.0.5" if "flchat" in host else "8.8.8.8", 443))]
        conn, seen = self.chain([(302, "https://file-stal-1.flchat.vn/a", b""), (200, None, b"x")])
        with self.assertRaises(p.FileError): p.download("https://file-stal-1.dlfl.vn/a", private, conn)
        self.assertEqual(seen, ["file-stal-1.dlfl.vn"])
        conn, _ = self.chain([(302, "/again", b"")] * (p.MAX_REDIRECTS + 2))
        with self.assertRaises(p.FileError): p.download("https://file-stal-1.dlfl.vn/a", resolve_public, conn)

    def test_actual_streaming_and_incomplete_body(self):
        self.assertEqual(p.download("https://zadn.vn/a", resolve_public, self.connection(length=3)), b"abc")
        with self.assertRaises(p.FileError): p.download("https://zadn.vn/a", resolve_public, self.connection(length=4))

    def test_redirect_and_limit_before_and_during_stream(self):
        for connection in [self.connection(status=302), self.connection(length=p.MAX_FILE + 1), self.connection(body=b"x" * (p.MAX_FILE + 1))]:
            with self.assertRaises(p.FileError): p.download("https://zadn.vn/a", resolve_public, connection)

    def test_202_and_empty_body_are_retried_like_javis(self):
        conn, seen = self.chain([(202, None, b""), (200, None, b""), (200, None, b"%PDF-1")])
        waits = []
        self.assertEqual(p.download("https://file-stal-1.dlfl.vn/a", resolve_public, conn, sleep=waits.append), b"%PDF-1")
        self.assertEqual(waits, [0.8, 1.5])
        conn, _ = self.chain([(202, None, b"")] * 6)
        with self.assertRaises(p.FileError) as error: p.download("https://file-stal-1.dlfl.vn/a", resolve_public, conn, sleep=lambda _s: None)
        self.assertIn("chưa sẵn sàng", str(error.exception))

class ZipTests(unittest.TestCase):
    def test_all_members_are_read_and_keep_archive_original(self):
        data = archive([("folder/a.txt", "Báo cáo thứ nhất".encode()), ("b.md", "Ghi chú thứ hai".encode())])
        result = p.process("hop.zip", data)
        self.assertEqual(result["memberCount"], 2)
        self.assertTrue(result["archive"])
        self.assertEqual([m["name"] for m in result["members"]], ["folder/a.txt", "b.md"])
        self.assertGreater(result["members"][0]["chars"], 0)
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
        with self.assertRaises(p.FileError): p.checked_zip(archive([(f"{i}.txt", b"a") for i in range(p.MAX_FILES + 1)]))
        with self.assertRaises(p.FileError): p.checked_zip(archive([("bomb.txt", b"a" * 100000)], zipfile.ZIP_DEFLATED))
        with self.assertRaises(p.FileError): p.checked_zip(archive([(f"{n}.txt", bytes([97 + n]) * p.MAX_FILE) for n in range(p.MAX_TOTAL // p.MAX_FILE)] + [("z.txt", b"z")]))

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
        with self.assertRaises(p.FileError): p.process("a.txt", b"x" * (p.MAX_TEXT + 1))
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

class UrlDiagnosticTests(unittest.TestCase):
    def test_unknown_host_names_host_only(self):
        with self.assertRaises(p.FileError) as ctx:
            p.validate_url("https://big-file.example-cdn.vn/secret/path?token=abc", resolver=lambda *a, **k: [(0, 0, 0, "", ("1.1.1.1", 443))])
        message = str(ctx.exception)
        self.assertIn("big-file.example-cdn.vn", message)
        self.assertNotIn("token", message)
        self.assertNotIn("secret", message)

    def test_http_scheme_reported(self):
        with self.assertRaises(p.FileError) as ctx:
            p.validate_url("http://zalo.me/f", resolver=lambda *a, **k: [(0, 0, 0, "", ("1.1.1.1", 443))])
        self.assertIn("giao thức: http", str(ctx.exception))

    def test_private_address_reported(self):
        with self.assertRaises(p.FileError) as ctx:
            p.validate_url("https://f.zdn.vn/x", resolver=lambda *a, **k: [(0, 0, 0, "", ("10.0.0.5", 443))])
        self.assertIn("mạng nội bộ", str(ctx.exception))

if __name__ == "__main__": unittest.main()
def xlsx(sheets, shared=()):
    """sheets: list of (name, state, rows) where rows are lists of (ref, type, value)."""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    entries = [("[Content_Types].xml", "<Types/>")]
    book = "".join(f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"' + (f' state="{s}"' if s else "") + '/>' for i, (n, s, _) in enumerate(sheets, 1))
    entries.append(("xl/workbook.xml", f"<workbook {ns}><sheets>{book}</sheets></workbook>"))
    rels = "".join(f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(sheets) + 1))
    entries.append(("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{rels}</Relationships>'))
    if shared:
        entries.append(("xl/sharedStrings.xml", f"<sst {ns}>" + "".join(f"<si><t>{t}</t></si>" for t in shared) + "</sst>"))
    for i, (_, _, rows) in enumerate(sheets, 1):
        body = "".join("<row>" + "".join(f'<c r="{ref}"' + (f' t="{t}"' if t else "") + f'><v>{v}</v></c>' for ref, t, v in row) + "</row>" for row in rows)
        entries.append((f"xl/worksheets/sheet{i}.xml", f"<worksheet {ns}><sheetData>{body}</sheetData></worksheet>"))
    return archive(entries)

class XlsxFilterTests(unittest.TestCase):
    def test_only_text_kept_empty_columns_hidden_sheets_and_long_floats_dropped(self):
        data = xlsx([
            ("PL1", None, [[("A1", "s", 0), ("Z1", "s", 1)], [("A2", None, "0.30000000000000004"), ("Z2", None, "12")], [("A3", None, "1"), ("Z3", None, "2")], [("A4", None, "1"), ("Z4", None, "2")], [("A5", None, "1"), ("Z5", None, "2")]]),
            ("DanhMuc", "hidden", [[("A1", "s", 2)]]),
        ], shared=["Vị trí", "Biên chế", "Bí mật nội bộ"])
        text = p.xlsx_text(data)
        self.assertIn("Vị trí\tBiên chế", text)
        self.assertIn("0.3\t12", text)
        self.assertIn("(lặp lại dòng trên 2 lần)", text)
        self.assertIn("bỏ qua sheet ẩn: DanhMuc", text)
        self.assertNotIn("Bí mật nội bộ", text)
        self.assertNotIn("\t\t", text)

    def test_long_sheet_is_trimmed_in_the_middle_with_a_clear_note_not_rejected(self):
        rows = [[("A1", None, "Mã"), ("B1", None, "Tên vị trí")]] + [[(f"A{i}", None, str(i)), (f"B{i}", None, "Chuyên viên " + "x" * 40 + str(i))] for i in range(2, 24000)]
        text = p.xlsx_text(xlsx([("VTVL", None, rows)]))
        self.assertLessEqual(len(text), p.MAX_TEXT)
        self.assertIn("Mã\tTên vị trí", text)
        self.assertIn("11999\t", text)
        self.assertIn("đã lược", text)
        self.assertIn('sheet "VTVL": lược', text)

    def test_small_sheet_has_no_trim_note(self):
        text = p.xlsx_text(xlsx([("A", None, [[("A1", None, "x")]])]))
        self.assertNotIn("lược", text)


class AllFilesTests(unittest.TestCase):
    """v1.10.0: đọc mọi tệp đọc được, nhận diện tệp không đuôi, nói thật với tệp chưa đọc được (theo Zalo Javis)."""
    def test_more_text_types(self):
        self.assertIn('"Báo cáo"', p.process("a.json", '{"tieu_de": "Báo cáo"}'.encode())["extractedText"])
        html = p.process("trang.html", "<html><style>x{}</style><script>bad()</script><p>Xin chào</p><p>Phường</p></html>".encode())["extractedText"]
        self.assertIn("Xin chào", html); self.assertIn("Phường", html); self.assertNotIn("bad()", html)
        self.assertIn("a\tb", p.process("bang.tsv", b"a\tb\n1\t2")["extractedText"])
        self.assertEqual(p.process("cau-hinh.yml", "ten: Phúc".encode())["mimeType"], "application/yaml")

    def test_file_without_extension_is_sniffed(self):
        result = p.process("tep-zalo", "Nội dung không đuôi".encode())
        self.assertEqual(result["fileName"], "tep-zalo.txt"); self.assertIn("không đuôi", result["extractedText"])
        docx = archive([("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Tờ trình</w:t></w:r></w:p></w:body></w:document>')])
        result = p.process("tep-zalo.bin", docx)
        self.assertEqual(result["fileName"], "tep-zalo.bin.docx"); self.assertIn("Tờ trình", result["extractedText"])
        self.assertEqual(p.sniff_ext(b"%PDF-1.7"), "pdf"); self.assertEqual(p.sniff_ext(b"ID3\x04"), "mp3")

    def test_audio_video_rar_are_reported_not_failed(self):
        audio = p.process("ghi-am.m4a", b"\x00\x00\x00\x20ftypM4A rest")
        self.assertEqual(audio["processingState"], "unsupported"); self.assertEqual(audio["fileKind"], "audio")
        self.assertIn("contentBase64", audio)
        video = p.process("clip.mp4", b"\x00\x00\x00\x20ftypisom")
        self.assertEqual(video["fileKind"], "video"); self.assertNotIn("contentBase64", video)
        rar = p.process("hop.rar", b"Rar!\x1a\x07\x00")
        self.assertEqual(rar["fileKind"], "archive"); self.assertIn("ZIP", rar["processingError"])

    def test_executable_is_refused(self):
        with self.assertRaises(p.FileError): p.process("chay.exe", b"MZ\x90\x00")
        with self.assertRaises(p.FileError): p.checked_zip(archive([("a.txt", "x"), ("b.bat", "del")]))

    def test_zip_keeps_going_past_unreadable_member(self):
        data = archive([("bao-cao.txt", "Báo cáo quý".encode()), ("ghi-am.mp3", b"ID3\x04rest")])
        result = p.process("hop.zip", data)
        self.assertIn("Báo cáo quý", result["extractedText"]); self.assertIn("chưa đọc được", result["extractedText"])
        skipped = [m for m in result["members"] if m.get("skipped")]
        self.assertEqual([m["name"] for m in skipped], ["ghi-am.mp3"])
        with self.assertRaises(p.FileError): p.process("rong.zip", archive([("a.mp3", b"ID3"), ("b.mov", b"x")]))

    def test_zip_with_47_weekly_schedules_and_a_folder(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("Lich tuan/", b"")
            for week in range(2, 49):
                z.writestr(f"Lich tuan/Tuan {week:02d}.txt", f"Tuần {week}: 08:00 Nguyễn Tấn Lập chủ trì họp".encode())
        result = p.process("Lich Chu tich.zip", buffer.getvalue())
        self.assertEqual(result["memberCount"], 47)
        self.assertIn("Tuần 48", result["extractedText"])

    def test_zip_over_limit_says_how_many_files(self):
        data = archive([(f"f{i}.txt", b"x") for i in range(p.MAX_FILES + 1)])
        with self.assertRaises(p.FileError) as ctx: p.checked_zip(data)
        self.assertIn(str(p.MAX_FILES + 1) + " tệp", str(ctx.exception))
