import base64
import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from service import Handler, slots

class PrivateServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join()
    def request(self, text, job='a' * 64):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        body = json.dumps({'fileName': 'a.txt', 'contentBase64': base64.b64encode(text.encode()).decode()})
        conn.request('POST', '/process', body, {'Content-Type': 'application/json', 'x-file-job': job})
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