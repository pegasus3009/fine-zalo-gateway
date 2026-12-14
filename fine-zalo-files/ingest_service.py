"""Dịch vụ ingest trong mạng nội bộ (cổng 8092): chạy tác vụ ingest và phục vụ kho bản gốc cho gateway.

Không ghi log tài liệu, đường dẫn hay nội dung yêu cầu.
"""
import hashlib
import hmac
import json
import os
import re
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from originals import Originals

slots = threading.BoundedSemaphore(1)
JOB_SECONDS = 1800
KEY_RE = re.compile(r"[a-f0-9]{64}")
SHA_RE = re.compile(r"[a-f0-9]{64}")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
STATE = {"store": None, "root": None, "token": None}


def worker_token(secret):
    """Khóa gọi API worker: HMAC(ORIGINALS_SECRET, "worker-api") (gateway src/ingest.mjs workerToken)."""
    return hmac.new(secret.encode(), b"worker-api", hashlib.sha256).hexdigest()


def load_config(env=os.environ):
    secret = env.get("ORIGINALS_SECRET", "")
    if len(secret) < 32:
        raise SystemExit("ORIGINALS_SECRET phải có ít nhất 32 ký tự.")
    root = Path(env.get("ORIGINALS_ROOT", "/originals"))
    store = Originals(root, secret.encode(), int(env.get("ORIGINALS_QUOTA_PER_OWNER", 5368709120)),
                      int(env.get("ORIGINALS_MIN_FREE", 5368709120)))
    return root, store


def mark_failed(root, store, key, message):
    """Đặt tác vụ failed và trả lại các tham chiếu bản gốc đã thêm; không đụng tác vụ đã done/failed."""
    try:
        from ingest import abort_job, read_json
        if read_json(root / "jobs" / key / "state.json", {}).get("state") not in ("done", "failed"):
            abort_job(root, key, store, message)
    except Exception:
        pass


def start_job(root, store, key):
    """Chạy run_job trong tiến trình con; một tác vụ mỗi lần."""
    if not slots.acquire(blocking=False):
        return False

    def work():
        child = None
        try:
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp", "FINE_FILE_SANDBOX": "1",
                   "LANG": "C.UTF-8", "OMP_THREAD_LIMIT": "1",
                   "ORIGINALS_ROOT": str(root), "ORIGINALS_SECRET": os.environ["ORIGINALS_SECRET"],
                   "ORIGINALS_QUOTA_PER_OWNER": str(store.quota), "ORIGINALS_MIN_FREE": str(store.min_free)}
            child = subprocess.Popen([sys.executable, str(Path(__file__).with_name("ingest.py")), key],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                                     start_new_session=True)
            code = child.wait(timeout=JOB_SECONDS)
            if code != 0:
                mark_failed(root, store, key, "Xử lý tệp gặp lỗi; không lưu tệp nào trong gói.")
        except subprocess.TimeoutExpired:
            if child:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
            mark_failed(root, store, key, "Xử lý tệp quá thời gian cho phép.")
        except Exception:
            pass
        finally:
            if child:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
            mark_failed(root, store, key, "Xử lý tệp bị gián đoạn; không lưu tệp nào trong gói.")
            try:
                store.sweep()
            except Exception:
                pass
            slots.release()

    threading.Thread(target=work, daemon=True).start()
    return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data):
        raw = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def authorized(self):
        """Mọi API trừ /health cần x-worker-auth đúng; sai hoặc chưa cấu hình thì trả 401."""
        token = STATE.get("token")
        given = self.headers.get("x-worker-auth", "")
        if token and hmac.compare_digest(given.encode(), token.encode()):
            return True
        self.reply(401, {"ok": False, "error": "Không có quyền."})
        return False

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        store, root = STATE["store"], STATE["root"]
        if url.path == "/health":
            ok = root.is_dir() and os.access(root, os.W_OK)
            return self.reply(200 if ok else 503, {"ok": ok})
        if not self.authorized():
            return None
        owner = (query.get("fineOwner") or [""])[0]
        if url.path in ("/originals/usage", "/originals/path"):
            if not UUID_RE.fullmatch(owner):
                return self.reply(400, {"ok": False, "error": "fineOwner không hợp lệ."})
            if url.path == "/originals/usage":
                return self.reply(200, store.usage(owner))
            sha = (query.get("sha256") or [""])[0]
            if not SHA_RE.fullmatch(sha):
                return self.reply(400, {"ok": False, "error": "sha256 không hợp lệ."})
            found = store.path(owner, sha)
            if not found:
                return self.reply(404, {"ok": False, "error": "Không có bản gốc."})
            return self.reply(200, {"path": str(Path(found).relative_to(root))})
        self.reply(404, {"ok": False})

    def do_POST(self):
        self.connection.settimeout(30)
        store, root = STATE["store"], STATE["root"]
        if not self.authorized():
            return None
        if self.path == "/ingest/start":
            key = self.headers.get("x-file-job", "")
            if not KEY_RE.fullmatch(key):
                return self.reply(400, {"ok": False, "error": "Mã tác vụ không hợp lệ."})
            job = root / "jobs" / key
            if not (job / "request.json").is_file():
                return self.reply(404, {"ok": False, "error": "Không có tác vụ."})
            if not (job / "state.json").exists():
                from ingest import write_json
                write_json(job / "state.json", {"state": "queued", "done": 0, "total": 0, "error": None})
            return self.reply(202, {"started": start_job(root, store, key)})
        if self.path == "/originals/release":
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= 4096:
                    raise ValueError()
                body = json.loads(self.rfile.read(size))
                owner, sha = body.get("fineOwner"), body.get("sha256")
            except Exception:
                return self.reply(400, {"ok": False, "error": "Yêu cầu không hợp lệ."})
            if not isinstance(owner, str) or not UUID_RE.fullmatch(owner) or not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
                return self.reply(400, {"ok": False, "error": "fineOwner hoặc sha256 không hợp lệ."})
            return self.reply(200, {"refs": store.release(owner, sha)})
        self.reply(404, {"ok": False})


def main():
    os.umask(0o077)
    STATE["root"], STATE["store"] = load_config()
    STATE["token"] = worker_token(os.environ["ORIGINALS_SECRET"])
    (STATE["root"] / "jobs").mkdir(exist_ok=True)
    ThreadingHTTPServer(("0.0.0.0", 8092), Handler).serve_forever()


if __name__ == "__main__":
    main()
