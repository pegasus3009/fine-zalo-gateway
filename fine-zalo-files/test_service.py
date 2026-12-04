import base64
import http.client
import json
import threading
import unittest
import os
import tempfile
import time
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from service import Handler, slots

class PrivateServiceTests(unittest.TestCase):
    def setUp(self):
        # A durable done checkpoint can precede child exit by a few milliseconds.
        self.assertTrue(slots.acquire(timeout=10))
        slots.release()
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join()
    def request(self, text, job='a' * 64, path='/process'):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        body = json.dumps({'fileName': 'a.txt', 'contentBase64': base64.b64encode(text.encode()).decode()})
        conn.request('POST', path, body, {'Content-Type': 'application/json', 'x-file-job': job})
        response = conn.getresponse(); data = json.loads(response.read()); conn.close(); return response.status, data
    def test_actual_http_to_local_processor_reads_full_text(self):
        status, data = self.request('Báo cáo công việc tiếng Việt từ gateway.')
        self.assertEqual(status, 200); self.assertEqual(data['extractedText'], 'Báo cáo công việc tiếng Việt từ gateway.'); self.assertEqual(data['processingState'], 'done')
    def test_classified_text_never_returns_binary_or_text(self):
        status, data = self.request('MẬT\nTài liệu kiểm thử công khai.')
        self.assertEqual(status, 200); self.assertFalse(data['ok']); self.assertNotIn('contentBase64', data); self.assertNotIn('extractedText', data)
    def test_invalid_job_is_rejected(self):
        self.assertEqual(self.request('hello', 'bad')[0], 400)
    def test_single_concurrent_processor_returns_preexecution_busy(self):
        slots.acquire()
        try: self.assertEqual(self.request('hello')[0], 429)
        finally: slots.release()

    def test_async_upload_status_continue_and_result_use_one_durable_job(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'FINE_FILE_JOB_DIR': root}):
            key = 'b' * 64
            slots.acquire()
            try:
                status, upload = self.request('PRIVATE_HTTP_FIXTURE', key, '/jobs/upload')
                self.assertEqual(status, 202); self.assertFalse(upload['started'])
                self.assertNotIn('PRIVATE_HTTP_FIXTURE', json.dumps(upload))
            finally: slots.release()
            status, action = self.request('', key, '/jobs/continue')
            self.assertEqual(status, 202); self.assertTrue(action['started'])
            until = time.monotonic() + 5
            while time.monotonic() < until:
                status, state = self.request('', key, '/jobs/status')
                if state['job']['state'] == 'done': break
                time.sleep(.02)
            self.assertEqual(state['job']['completed'], 1)
            self.assertNotIn('PRIVATE_HTTP_FIXTURE', json.dumps(state))
            status, result = self.request('', key, '/jobs/result')
            self.assertTrue(result['ok']); self.assertIn('PRIVATE_HTTP_FIXTURE', result['extractedText'])
            from file_jobs import Jobs
            self.assertEqual(Jobs(root).create(key, 'a.txt', b'PRIVATE_HTTP_FIXTURE')['completed'], 1)

    def test_http_exports_all_formats_without_service_privileged_environment(self):
        import shutil
        try:
            import docx  # noqa: F401
        except ImportError:
            self.skipTest('Cần python3-docx (có trong image).')
        from file_jobs import Jobs
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'FINE_FILE_JOB_DIR': root}):
            key = 'c' * 64
            jobs = Jobs(root); jobs.create(key, 'mau.txt', 'Nội dung tiếng Việt kiểm thử xuất.'.encode()); jobs.run(key)
            for format in ('md', 'docx', 'pdf'):
                if format == 'pdf' and not shutil.which('libreoffice'): continue
                conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=70)
                conn.request('POST', '/jobs/export', json.dumps({'format': format}), {'Content-Type': 'application/json', 'x-file-job': key})
                response = conn.getresponse(); data = json.loads(response.read()); conn.close()
                self.assertEqual(response.status, 200); self.assertTrue(data['ok'])
                content = base64.b64decode(data['contentBase64'])
                self.assertTrue(content.startswith(b'%PDF') if format == 'pdf' else content.startswith(b'PK') if format == 'docx' else 'tiếng Việt'.encode() in content)
                self.assertEqual(jobs.status(key)['completed'], 1)
