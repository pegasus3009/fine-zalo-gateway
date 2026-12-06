import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

from file_jobs import Jobs
import native_processor as p

KEY = 'a' * 64


def archive(entries):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as z:
        for name, content in entries:
            z.writestr(name, content)
    return out.getvalue()


class DurableJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.jobs = Jobs(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_real_worker_exit_after_8_of_15_resumes_at_9(self):
        source = ('A' * 60000 + 'B' * 60000) * 7 + 'C' * 60000
        self.jobs.create(KEY, 'long.txt', source.encode())
        script = "from file_jobs import Jobs; import os,sys; Jobs(sys.argv[1]).run(sys.argv[2], after_unit=lambda n: os._exit(19) if n == 8 else None)"
        child = subprocess.run([sys.executable, '-c', script, self.tmp.name, KEY], cwd=Path(__file__).parent, capture_output=True)
        self.assertEqual(child.returncode, 19)
        self.assertEqual(child.stdout, b''); self.assertEqual(child.stderr, b'')
        before = self.jobs.status(KEY)
        self.assertEqual(before['total'], 15); self.assertEqual(before['completed'], 8)
        completed = []
        after = Jobs(self.tmp.name).run(KEY, after_unit=completed.append)
        self.assertEqual(completed, list(range(9, 16)))
        self.assertEqual(after['state'], 'done'); self.assertEqual(after['characters'], 900000)
        self.assertEqual(after['checksum'], before['checksum'])
        self.assertTrue(self.jobs.result(KEY)['ok'])

    def test_failed_part_never_completes_and_retry_skips_done(self):
        self.jobs.create(KEY, 'a.txt', b'fixture')
        seen = []
        def failure(): raise p.FileError('Bộ đọc chưa sẵn sàng.')
        with patch.object(p, 'document_units', return_value=[('1', lambda: ('xong', False)), ('2', failure)]):
            self.assertEqual(self.jobs.run(KEY)['state'], 'partial')
        self.assertFalse(self.jobs.result(KEY)['ok'])
        with patch.object(p, 'document_units', return_value=[('1', lambda: self.fail('Không đọc lại phần 1')), ('2', lambda: ('khôi phục', False))]):
            self.assertEqual(self.jobs.run(KEY, 'retry_failed', after_unit=seen.append)['state'], 'done')
        self.assertEqual(seen, [2])

    def test_duplicate_upload_checksum_conflict_and_explicit_restart(self):
        data = b'A' * 60001
        self.jobs.create(KEY, 'a.txt', data); self.jobs.run(KEY)
        self.assertEqual(self.jobs.create(KEY, 'a.txt', data)['completed'], 2)
        with self.assertRaises(p.FileError): self.jobs.create(KEY, 'a.txt', b'changed')
        seen = []
        self.jobs.run(KEY, 'restart', after_unit=seen.append)
        self.assertEqual(seen, [1, 2])
        self.assertEqual(len(list(Path(self.tmp.name).glob('*/source'))), 1)

    def test_blocked_text_and_archive_never_return_content_or_ocr(self):
        data = archive([('a.txt', b'public'), ('b.txt', 'MẬT\nDữ liệu mẫu'.encode())])
        self.jobs.create(KEY, 'a.zip', data)
        with patch.object(p, 'ocr', side_effect=AssertionError('Không OCR tài liệu đã nhận diện mật')):
            self.assertEqual(self.jobs.run(KEY)['state'], 'blocked')
        result = self.jobs.result(KEY)
        self.assertFalse(result['ok']); self.assertNotIn('extractedText', result); self.assertNotIn('contentBase64', result)
        with self.assertRaises(p.FileError): self.jobs.run(KEY, 'restart')
        self.assertEqual(self.jobs.status(KEY)['characters'], 0)

    def test_classified_filename_is_blocked_before_reader(self):
        status = self.jobs.create(KEY, 'MẬT.pdf', b'%PDF-fixture')
        self.assertEqual(status['state'], 'blocked')
        with patch.object(p, 'document_units', side_effect=AssertionError('Không đọc/OCR tên tệp đã đánh dấu mật')):
            with self.assertRaises(p.FileError): self.jobs.run(KEY)

    def test_page_classification_erases_prior_checkpoint_text(self):
        self.jobs.create(KEY, 'a.txt', b'fixture')
        with patch.object(p, 'document_units', return_value=[('1', lambda: ('public', False)), ('2', lambda: ('MẬT\nNội dung', True))]):
            self.assertEqual(self.jobs.run(KEY)['state'], 'blocked')
        with self.jobs.connect() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT text FROM units')], ['', ''])

    def test_missing_doc_converter_retains_private_source(self):
        data = bytes.fromhex('d0cf11e0a1b11ae1') + b'fixture'
        self.jobs.create(KEY, 'legacy.doc', data)
        with patch.dict(os.environ, {'FINE_FILE_SANDBOX': '1'}), patch('shutil.which', return_value=None):
            result = self.jobs.run(KEY)
        self.assertEqual(result['state'], 'failed'); self.assertIn('LibreOffice', result['error'])
        self.assertEqual((Path(self.tmp.name) / KEY / 'source').read_bytes(), data)

    def test_local_pdf_scan_vietnamese_pages_and_text_layer(self):
        try:
            from reportlab.pdfgen import canvas
            from reportlab.lib.utils import ImageReader
            from test_processor import LocalOCRTests
        except ImportError:
            self.skipTest('Cần reportlab và bộ test OCR cục bộ (chạy trong image).')
        out = io.BytesIO(); pdf = canvas.Canvas(out, pagesize=(900, 650))
        pdf.drawString(30, 600, 'This is the full text layer of this public test page.'); pdf.showPage()
        pdf.drawImage(ImageReader(LocalOCRTests().image()), 20, 250, width=860, height=200); pdf.showPage(); pdf.save()
        self.jobs.create(KEY, 'scan.pdf', out.getvalue())
        with patch.dict(os.environ, {'FINE_FILE_SANDBOX': '1'}): result = self.jobs.run(KEY)
        self.assertEqual(result['state'], 'done'); self.assertEqual(result['total'], 2)
        self.assertEqual([u['ocr'] for u in result['units']], [0, 1])
        self.assertIn('Việt Nam', self.jobs.result(KEY)['extractedText'])
        with patch.object(p, 'ocr', side_effect=AssertionError('Không OCR lại trang đã xong')):
            self.assertEqual(self.jobs.run(KEY)['completed'], 2)

    def test_docx_pptx_xlsx_and_multi_file_zip(self):
        docx = archive([('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Báo cáo mẫu</w:t></w:r></w:p></w:body></w:document>')])
        pptx = archive([('ppt/slides/slide1.xml', '<p:sld xmlns:p="urn:p" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:t>Nội dung slide mẫu</a:t></p:sld>')])
        xlsx = archive([
            ('xl/workbook.xml', '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Phụ lục" r:id="r1"/></sheets></workbook>'),
            ('xl/_rels/workbook.xml.rels', '<Relationships><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>'),
            ('xl/worksheets/sheet1.xml', '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row><c r="A1" t="inlineStr"><is><t>Số liệu mẫu</t></is></c></row></sheetData></worksheet>')])
        data = archive([('a.docx', docx), ('b.pptx', pptx), ('c.xlsx', xlsx)])
        self.jobs.create(KEY, 'multi.zip', data)
        result = self.jobs.run(KEY)
        self.assertEqual(result['completed'], 3); self.assertEqual(result['state'], 'done')
        text = self.jobs.result(KEY)['extractedText']
        for value in ['Báo cáo mẫu', 'Nội dung slide mẫu', 'Số liệu mẫu']: self.assertIn(value, text)
        full = self.jobs.result(KEY)
        self.assertTrue(full['archive']); self.assertEqual(full['memberCount'], 3)
        self.assertEqual([m['name'] for m in full['members']], ['a.docx', 'b.pptx', 'c.xlsx'])
        self.assertTrue(all(m['chars'] > 0 for m in full['members']))

    def test_zip_with_unreadable_member_completes_and_marks_it(self):
        data = archive([('a.txt', 'Biên bản họp'), ('b.mp3', 'ID3 nhạc'), ('c.json', '{"so": 1}')])
        self.jobs.create(KEY, 'hop.zip', data)
        self.assertEqual(self.jobs.run(KEY)['state'], 'done')
        full = self.jobs.result(KEY)
        self.assertIn('Biên bản họp', full['extractedText']); self.assertIn('"so": 1', full['extractedText'])
        self.assertEqual([m['name'] for m in full['members'] if m.get('skipped')], ['b.mp3'])

    def test_xlsx_keeps_v186_text_filter(self):
        ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        xlsx = archive([
            ('xl/workbook.xml', f'<workbook {ns}><sheets><sheet name="PL1" r:id="r1"/><sheet name="DM" r:id="r2" state="hidden"/></sheets></workbook>'),
            ('xl/_rels/workbook.xml.rels', '<Relationships><Relationship Id="r1" Target="worksheets/sheet1.xml"/><Relationship Id="r2" Target="worksheets/sheet2.xml"/></Relationships>'),
            ('xl/worksheets/sheet1.xml', f'<worksheet {ns}><sheetData><row><c r="A1" t="inlineStr"><is><t>Mã</t></is></c><c r="Z1" t="inlineStr"><is><t>Tên</t></is></c></row><row><c r="A2"><v>0.30000000000000004</v></c><c r="Z2"><v>12</v></c></row></sheetData></worksheet>'),
            ('xl/worksheets/sheet2.xml', f'<worksheet {ns}><sheetData><row><c r="A1" t="inlineStr"><is><t>Danh mục ẩn</t></is></c></row></sheetData></worksheet>')])
        self.jobs.create(KEY, 'vtvl.xlsx', xlsx)
        self.assertEqual(self.jobs.run(KEY)['state'], 'done')
        text = self.jobs.result(KEY)['extractedText']
        self.assertIn('Mã\tTên', text); self.assertIn('0.3\t12', text)
        self.assertIn('bỏ qua sheet ẩn: DM', text); self.assertNotIn('Danh mục ẩn', text)
        self.assertNotIn('A1:', text)

    def test_exact_limits_and_private_manifest_projection(self):
        self.assertEqual(p.MAX_FILE, 10 * 1024 * 1024); self.assertEqual(p.MAX_FILES, 100)
        self.assertEqual(p.MAX_PAGES, 400); self.assertEqual(p.MAX_OCR_PAGES, 80); self.assertEqual(p.MAX_DOC, 30 * 1024 * 1024)
        with self.assertRaises(p.FileError): self.jobs.create(KEY, 'a.txt', b'x' * (p.MAX_DOC + 1))
        with self.assertRaises(p.FileError): self.jobs.create(KEY, 'a.png', b'x' * (p.MAX_FILE + 1))
        self.jobs.create(KEY, 'a.txt', b'PRIVATE_FIXTURE_MARKER'); self.jobs.run(KEY)
        status = json.dumps(self.jobs.status(KEY))
        self.assertNotIn('PRIVATE_FIXTURE_MARKER', status); self.assertNotIn('contentBase64', status)
        self.assertEqual((Path(self.tmp.name) / KEY / 'source').stat().st_mode & 0o777, 0o600)

    def test_actual_markdown_docx_pdf_exports_are_idempotent(self):
        try:
            from docx import Document
        except ImportError:
            self.skipTest('Cần python3-docx (có trong image).')
        self.jobs.create(KEY, 'source.txt', 'Báo cáo mẫu tiếng Việt\nNội dung đầy đủ để kiểm thử xuất tệp.'.encode())
        self.jobs.run(KEY)
        md = self.jobs.export(KEY, 'md')
        self.assertIn('Báo cáo mẫu', base64.b64decode(md['contentBase64']).decode())
        docx = self.jobs.export(KEY, 'docx')
        doc = Document(io.BytesIO(base64.b64decode(docx['contentBase64'])))
        self.assertIn('Báo cáo mẫu tiếng Việt', '\n'.join(p.text for p in doc.paragraphs))
        import shutil
        if not shutil.which('libreoffice'):
            self.skipTest('Cần LibreOffice (có trong image) để xuất PDF.')
        with patch.dict(os.environ, {'FINE_FILE_SANDBOX': '1'}): pdf = self.jobs.export(KEY, 'pdf')
        self.assertTrue(base64.b64decode(pdf['contentBase64']).startswith(b'%PDF-'))
        with patch.object(p, 'command', side_effect=AssertionError('Không dựng lại export đã xong')):
            self.assertEqual(self.jobs.export(KEY, 'pdf'), pdf)

    def test_exports_blocked_for_partial_and_retention_cleans_only_new_job_store(self):
        self.jobs.create(KEY, 'a.txt', b'fixture')
        with self.assertRaises(p.FileError): self.jobs.export(KEY, 'md')
        self.jobs.prune(now=time.time() + 72 * 3600 + 1)
        self.assertFalse((Path(self.tmp.name) / KEY).exists())
        with self.assertRaises(p.FileError): self.jobs.status(KEY)


if __name__ == '__main__': unittest.main()
