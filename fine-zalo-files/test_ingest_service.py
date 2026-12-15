import hashlib
import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import ingest_service as svc
from originals import Originals

OWNER = "11111111-2222-4333-8444-555555555555"


class ServiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        svc.STATE["root"] = self.root
        svc.STATE["store"] = self.store = Originals(self.root, b"s" * 32, 10 ** 6, 0)
        svc.STATE["token"] = svc.worker_token("s" * 32)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), svc.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, headers=None, auth=True):
        con = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        sent = {**({"x-worker-auth": svc.worker_token("s" * 32)} if auth else {}), **(headers or {})}
        con.request(method, path, body=json.dumps(body) if body is not None else None, headers=sent)
        r = con.getresponse()
        return r.status, json.loads(r.read())

    def put(self, data):
        f = self.root / "x.bin"
        f.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        self.store.put(OWNER, f, sha, "x", "text/plain")
        return sha

    def test_health(self):
        self.assertEqual(self.call("GET", "/health"), (200, {"ok": True}))

    def test_usage_path_release(self):
        sha = self.put(b"abc")
        self.assertEqual(self.call("GET", f"/originals/usage?fineOwner={OWNER}")[1]["files"], 1)
        status, body = self.call("GET", f"/originals/path?fineOwner={OWNER}&sha256={sha}")
        self.assertEqual(status, 200)
        self.assertTrue((self.root / body["path"]).is_file())
        self.assertEqual(self.call("POST", "/originals/release", {"fineOwner": OWNER, "sha256": sha}), (200, {"refs": 0}))
        self.assertEqual(self.call("GET", f"/originals/path?fineOwner={OWNER}&sha256={'0' * 64}")[0], 404)

    def test_validation(self):
        self.assertEqual(self.call("GET", "/originals/usage?fineOwner=x")[0], 400)
        self.assertEqual(self.call("GET", f"/originals/path?fineOwner={OWNER}&sha256=ABC")[0], 400)
        self.assertEqual(self.call("POST", "/originals/release", {"fineOwner": OWNER, "sha256": "A" * 64})[0], 400)
        self.assertEqual(self.call("POST", "/ingest/start", headers={"x-file-job": "zz"})[0], 400)
        self.assertEqual(self.call("POST", "/ingest/start", headers={"x-file-job": "a" * 64})[0], 404)

    def test_api_requires_worker_auth(self):
        sha = self.put(b"abc")
        self.assertEqual(self.call("GET", "/health", auth=False)[0], 200)
        for headers in ({}, {"x-worker-auth": "0" * 64}):
            self.assertEqual(self.call("GET", f"/originals/usage?fineOwner={OWNER}", headers=headers, auth=False)[0], 401)
            self.assertEqual(self.call("GET", f"/originals/path?fineOwner={OWNER}&sha256={sha}", headers=headers, auth=False)[0], 401)
            self.assertEqual(self.call("POST", "/originals/release", {"fineOwner": OWNER, "sha256": sha}, headers=headers, auth=False)[0], 401)
            self.assertEqual(self.call("POST", "/ingest/start", headers={**headers, "x-file-job": "a" * 64}, auth=False)[0], 401)
        self.assertEqual(self.store.refs(OWNER, sha), 1)  # không có gì bị trả lại
        svc.STATE["token"] = None  # chưa cấu hình khóa: từ chối hết
        self.assertEqual(self.call("GET", f"/originals/usage?fineOwner={OWNER}")[0], 401)

    def test_worker_token_matches_gateway(self):
        import hashlib, hmac
        self.assertEqual(svc.worker_token("k" * 40), hmac.new(b"k" * 40, b"worker-api", hashlib.sha256).hexdigest())

    def test_config_refuses_short_secret(self):
        with self.assertRaises(SystemExit):
            svc.load_config({"ORIGINALS_SECRET": "short"})

    def test_mark_failed_drops_put_refs(self):
        import ingest
        key = "c" * 64
        job = self.root / "jobs" / key
        job.mkdir(parents=True)
        (job / "request.json").write_text(json.dumps({"fineOwner": OWNER, "fileName": "a.zip", "source": "source.bin"}))
        sha = self.put(b"zzz")
        ingest.write_json(job / "state.json", {"state": "running", "done": 1, "total": 2, "error": None, "putRefs": [sha]})
        svc.mark_failed(self.root, self.store, key, "Xử lý tệp quá thời gian cho phép.")
        state = json.loads((job / "state.json").read_text(encoding="utf-8"))
        self.assertEqual((state["state"], state["putRefs"]), ("failed", []))
        self.assertIsNone(self.store.refs(OWNER, sha))
        svc.mark_failed(self.root, self.store, key, "lần hai")  # đã failed: không đổi
        self.assertEqual(json.loads((job / "state.json").read_text(encoding="utf-8"))["error"], "Xử lý tệp quá thời gian cho phép.")


if __name__ == "__main__":
    unittest.main()
