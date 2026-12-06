"""Private Docker-network-only processor; no port publication, external downloads or secrets."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

slots = threading.BoundedSemaphore(1)

def start_job(key, action):
    """Background native processing survives the lifetime of the HTTP request."""
    if not slots.acquire(blocking=False):
        return False
    def work():
        child = None
        try:
            env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': '/tmp',
                   'FINE_FILE_SANDBOX': '1', 'FINE_FILE_JOB_DIR': os.environ['FINE_FILE_JOB_DIR'],
                   'LANG': 'C.UTF-8', 'OMP_THREAD_LIMIT': '1'}
            child = subprocess.Popen([sys.executable, str(Path(__file__).with_name('file_jobs.py')), key, action],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, start_new_session=True)
            child.wait(timeout=125)
        except Exception:
            pass  # Interrupted state is resumed from durable units, never logged.
        finally:
            if child:
                try: os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                child.wait()
            slots.release()
    threading.Thread(target=work, daemon=True).start()
    return True

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log documents, signed URLs or request bodies.

    def reply(self, status, data):
        raw = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw))); self.end_headers()
        try: self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError): pass

    def do_GET(self):
        if self.path != '/health': return self.reply(404, {"ok": False})
        ok = True
        d = os.environ.get('FINE_FILE_JOB_DIR')
        if d: ok = os.path.isdir(d) and os.access(d, os.W_OK)
        self.reply(200 if ok else 503, {"ok": ok, "jobs": bool(d)})

    def do_POST(self):
        self.connection.settimeout(60)  # thân yêu cầu tới 45 MB (tài liệu 30 MiB)
        size = self.headers.get("Content-Length", "")
        key = self.headers.get('x-file-job', '')
        if self.path not in ('/process', '/jobs/upload', '/jobs/status', '/jobs/continue', '/jobs/retry_failed', '/jobs/restart', '/jobs/result', '/jobs/export') or not re.fullmatch(r"[a-f0-9]{64}", key):
            self.reply(400, {"ok": False, "error": "Yêu cầu bộ xử lý không hợp lệ."}); return
        if not size.isdecimal() or not 0 < int(size) <= 45000000:
            self.reply(413, {"ok": False, "error": "Yêu cầu file vượt 45 MB."}); return
        if self.path.startswith('/jobs/'):
            if not os.environ.get('FINE_FILE_JOB_DIR'):
                self.reply(503, {'ok': False, 'error': 'Chưa cấu hình volume tiến độ tệp cục bộ.'}); return
            try:
                from file_jobs import Jobs
                from native_processor import FileError
                raw = self.rfile.read(int(size))
                if len(raw) != int(size): raise ValueError()
                request = json.loads(raw)
                jobs = Jobs(os.environ['FINE_FILE_JOB_DIR'])
                if self.path == '/jobs/upload':
                    jobs.create(key, request.get('fileName'), base64.b64decode(request.get('contentBase64', ''), validate=True))
                    started = start_job(key, 'continue')
                    self.reply(202, {'ok': True, 'started': started, 'job': jobs.status(key)}); return
                status = jobs.status(key)
                if self.path == '/jobs/result':
                    self.reply(200, jobs.result(key)); return
                if self.path == '/jobs/export':
                    format = request.get('format')
                    if format not in ('md', 'docx', 'pdf'): raise FileError('Định dạng xuất không hợp lệ.')
                    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': '/tmp',
                           'FINE_FILE_SANDBOX': '1', 'FINE_FILE_JOB_DIR': os.environ['FINE_FILE_JOB_DIR'],
                           'LANG': 'C.UTF-8', 'OMP_THREAD_LIMIT': '1'}
                    output = subprocess.run([sys.executable, str(Path(__file__).with_name('file_jobs.py')), key, 'export', format],
                                            capture_output=True, timeout=65, env=env)
                    if output.returncode or len(output.stdout) > 15000000: raise FileError('Chưa xuất được tệp; tiến độ vẫn được giữ.')
                    self.reply(200, {'ok': True, **json.loads(output.stdout)}); return
                if self.path == '/jobs/status':
                    self.reply(200, {'ok': True, 'job': status}); return
                if status['state'] == 'blocked':
                    self.reply(409, {'ok': False, 'error': 'Tài liệu MẬT bị chặn.'}); return
                action = self.path.rsplit('/', 1)[1]
                self.reply(202, {'ok': True, 'started': start_job(key, action), 'job': status}); return
            except FileError as error:
                self.reply(400, {'ok': False, 'error': str(error)}); return
            except OSError:
                # Thường do volume /jobs thuộc root (tạo từ ảnh cũ): gateway sẽ dùng bộ đọc cũ.
                self.reply(503, {'ok': False, 'error': 'Thư mục tiến độ /jobs chưa ghi được; dùng bộ đọc thường.'}); return
            except Exception:
                self.reply(400, {'ok': False, 'error': 'Yêu cầu tác vụ tệp không hợp lệ.'}); return
        if not slots.acquire(blocking=False):
            self.reply(429, {"ok": False, "error": "Bộ xử lý file đang bận."}); return
        child = None
        try:
            raw = self.rfile.read(int(size))
            if len(raw) != int(size): raise ValueError()
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp", "FINE_FILE_SANDBOX": "1", "LANG": "C.UTF-8", "OMP_THREAD_LIMIT": "1"}
            # Keep the current gateway's legacy processor/format/filter behavior untouched.
            # Native formats enter /jobs/upload through receiveNativeAttachment instead.
            child = subprocess.Popen([sys.executable, str(Path(__file__).with_name("processor.py"))], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, start_new_session=True)
            output, _ = child.communicate(raw, timeout=120)
            if len(output) > 45000000: raise ValueError()
            data = json.loads(output)
            self.reply(200, data)
        except subprocess.TimeoutExpired:
            self.reply(200, {"ok": False, "processingState": "error", "error": "Xử lý file quá 120 giây; không tự thử lại."})
        except Exception:
            self.reply(200, {"ok": False, "processingState": "error", "error": "Bộ xử lý file gặp lỗi; không tự thử lại."})
        finally:
            if child:
                try: os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                child.wait()
            slots.release()

if __name__ == "__main__":
    os.umask(0o077)
    if os.environ.get('FINE_FILE_JOB_DIR'):
        def clean():
            from file_jobs import Jobs
            jobs = Jobs(os.environ['FINE_FILE_JOB_DIR'])
            while True:
                try: jobs.prune()
                except Exception: pass
                threading.Event().wait(600)
        threading.Thread(target=clean, daemon=True).start()
        def drain():
            from file_jobs import Jobs
            jobs = Jobs(os.environ['FINE_FILE_JOB_DIR'])
            while True:
                try:
                    with jobs.connect() as db:
                        pending = db.execute("SELECT id FROM jobs WHERE state IN ('pending','processing','paused') ORDER BY created LIMIT 1").fetchone()
                    if pending: start_job(pending['id'], 'continue')
                except Exception: pass
                threading.Event().wait(3)
        threading.Thread(target=drain, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8091), Handler).serve_forever()
