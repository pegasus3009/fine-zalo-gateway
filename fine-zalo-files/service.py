"""Private Docker-network-only processor; no port publication, external downloads or secrets."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

slots = threading.BoundedSemaphore(1)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log documents, signed URLs or request bodies.

    def reply(self, status, data):
        raw = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw))); self.end_headers()
        try: self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError): pass

    def do_POST(self):
        self.connection.settimeout(15)
        size = self.headers.get("Content-Length", "")
        if self.path != "/process" or not re.fullmatch(r"[a-f0-9]{64}", self.headers.get("x-file-job", "")):
            self.reply(400, {"ok": False, "error": "Yêu cầu bộ xử lý không hợp lệ."}); return
        if not size.isdecimal() or not 0 < int(size) <= 15000000:
            self.reply(413, {"ok": False, "error": "Yêu cầu file vượt 15 MB."}); return
        if not slots.acquire(blocking=False):
            self.reply(429, {"ok": False, "error": "Bộ xử lý file đang bận."}); return
        child = None
        try:
            raw = self.rfile.read(int(size))
            if len(raw) != int(size): raise ValueError()
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp", "FINE_FILE_SANDBOX": "1", "LANG": "C.UTF-8", "OMP_THREAD_LIMIT": "1"}
            child = subprocess.Popen([sys.executable, str(Path(__file__).with_name("processor.py"))], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, start_new_session=True)
            output, _ = child.communicate(raw, timeout=120)
            if len(output) > 15000000: raise ValueError()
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
    ThreadingHTTPServer(("0.0.0.0", 8091), Handler).serve_forever()