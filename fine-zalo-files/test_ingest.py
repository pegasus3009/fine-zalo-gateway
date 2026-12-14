import hashlib
import io
import json
import os
import random
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import ingest
from originals import Originals

OWNER = "11111111-2222-4333-8444-555555555555"
KEY = "a" * 64


def sha(data):
    return hashlib.sha256(data).hexdigest()


def make_zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries:
            z.writestr(name, data)
    return buf.getvalue()


def make_pdf(text):
    from reportlab.pdfgen import canvas
    out = io.BytesIO()
    pdf = canvas.Canvas(out)
    pdf.drawString(72, 700, text)
    pdf.showPage()
    pdf.save()
    return out.getvalue()


class IngestTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "originals"
        self.store = Originals(self.root, b"s" * 32, quota=10 ** 9, min_free=0)

    def make_job(self, data, file_name="goi.zip", key=KEY):
        job = self.root / "jobs" / key
        job.mkdir(parents=True)
        (job / "source.bin").write_bytes(data)
        (job / "request.json").write_text(json.dumps({
            "fineOwner": OWNER, "fileName": file_name, "source": "source.bin",
            "sha256": sha(data), "plan": {}}), encoding="utf-8")
        return job

    def read(self, job, name):
        return json.loads((job / name).read_text(encoding="utf-8"))

    def test_job_writes_manifest_and_text_parts(self):
        rnd = random.Random(7)
        big = " ".join("".join(rnd.choice("abcdefghijklmnopqrstuvxyz") for _ in range(rnd.randint(3, 9))) for _ in range(110000))
        self.assertGreater(len(big), 500000)  # 2 phần
        job = self.make_job(make_zip([("a.txt", "Xin chào a"), ("thu/b.txt", big), ("c.txt", "Nội dung c")]))
        ingest.run_job(self.root, KEY, self.store)
        state = self.read(job, "state.json")
        self.assertEqual((state["state"], state["done"], state["total"], state["error"]), ("done", 3, 3, None))
        rows = self.read(job, "manifest.json")
        self.assertEqual([r["path"] for r in rows], ["a.txt", "thu/b.txt", "c.txt"])
        for i, r in enumerate(rows):
            self.assertEqual(r["fileId"], r["sha256"][:16] + "-" + str(i))
            self.assertTrue(r["stored"])
            self.assertEqual(r["textState"], "ok")
            self.assertIsNone(r["error"])
            self.assertTrue(self.store.path(OWNER, r["sha256"]))
        self.assertEqual([r["parts"] for r in rows], [1, 2, 1])
        parts = [(job / "text" / f"{rows[1]['fileId']}.{n}.txt").read_text(encoding="utf-8") for n in (1, 2)]
        self.assertTrue(all(len(p) <= 500000 for p in parts))
        self.assertEqual("".join(parts).strip(), big.strip())
        self.assertEqual((job / "text" / f"{rows[0]['fileId']}.1.txt").read_text(encoding="utf-8"), "Xin chào a")
        src = self.read(job, "state.json")["source"]
        self.assertTrue(src["stored"])
        self.assertTrue(self.store.path(OWNER, src["sha256"]))

    def test_job_resumes_after_crash_without_duplicating_rows(self):
        job = self.make_job(make_zip([("a.txt", "một"), ("b.txt", "hai"), ("c.txt", "ba")]))
        real = ingest.write_json
        calls = {"n": 0}

        def flaky(path, data):
            if Path(path).name == "manifest.json":
                calls["n"] += 1
                if calls["n"] == 2:
                    raise KeyboardInterrupt()
            real(path, data)

        with mock.patch.object(ingest, "write_json", flaky):
            with self.assertRaises(KeyboardInterrupt):
                ingest.run_job(self.root, KEY, self.store)
        self.assertEqual(len(self.read(job, "manifest.json")), 1)
        ingest.run_job(self.root, KEY, self.store)
        rows = self.read(job, "manifest.json")
        self.assertEqual([r["path"] for r in rows], ["a.txt", "b.txt", "c.txt"])
        self.assertEqual(len({r["fileId"] for r in rows}), 3)
        self.assertEqual(self.read(job, "state.json")["state"], "done")
        for r in rows:
            self.assertTrue((job / "text" / f"{r['fileId']}.1.txt").exists())

    def test_duplicate_members_one_blob_two_rows(self):
        job = self.make_job(make_zip([("a.txt", "giống nhau"), ("b.txt", "giống nhau")]))
        ingest.run_job(self.root, KEY, self.store)
        rows = self.read(job, "manifest.json")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["sha256"], rows[1]["sha256"])
        self.assertNotEqual(rows[0]["fileId"], rows[1]["fileId"])
        self.assertEqual(self.store.usage(OWNER)["files"], 2)  # 1 blob nội dung + ZIP gốc

    def test_classified_member_fails_job_and_drops_only_new_blobs(self):
        old = self.root / "old.bin"
        old.write_bytes(b"da co")
        self.store.put(OWNER, old, sha(b"da co"), "old.txt", "text/plain")
        job = self.make_job(make_zip([
            ("a.txt", "bình thường"), ("co.txt", "da co"), ("z.txt", "MẬT\nNội dung kín")]))
        ingest.run_job(self.root, KEY, self.store)
        state = self.read(job, "state.json")
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["error"], "Tài liệu có dấu MẬT bị chặn; không lưu tệp nào trong gói.")
        self.assertIsNone(self.store.path(OWNER, sha("bình thường".encode())))
        self.assertIsNone(self.store.path(OWNER, sha("MẬT\nNội dung kín".encode())))
        self.assertTrue(self.store.path(OWNER, sha(b"da co")))
        self.assertEqual(self.store.usage(OWNER)["files"], 1)
        self.assertEqual(self.store.usage(OWNER)["files"], 1)

    def test_quota_exceeded_keeps_text_marks_stored_false(self):
        small = Originals(self.root, b"s" * 32, quota=60, min_free=0)
        job = self.make_job(make_zip([("a.txt", "x" * 30), ("b.txt", "y" * 30), ("c.txt", "z" * 30)]))
        ingest.run_job(self.root, KEY, small)
        rows = self.read(job, "manifest.json")
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["textState"] for r in rows], ["ok"] * 3)
        self.assertTrue(any(not r["stored"] and "hạn mức" in r["storeNote"] for r in rows))
        for r in rows:
            self.assertTrue((job / "text" / f"{r['fileId']}.1.txt").exists())
        state = self.read(job, "state.json")
        self.assertEqual(state["state"], "done")
        self.assertFalse(state["source"]["stored"])
        self.assertTrue(state["source"]["storeNote"])

    def test_single_pdf_not_zip_is_one_row(self):
        data = make_pdf("Bao cao thang muoi hai")
        job = self.make_job(data, "bao-cao.pdf")
        with mock.patch.dict(os.environ, {"FINE_FILE_SANDBOX": "1"}):
            ingest.run_job(self.root, KEY, self.store)
        rows = self.read(job, "manifest.json")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "bao-cao.pdf")
        self.assertEqual(rows[0]["mime"], "application/pdf")
        self.assertEqual(rows[0]["textState"], "ok")
        self.assertIn("Bao cao", (job / "text" / f"{rows[0]['fileId']}.1.txt").read_text(encoding="utf-8"))
        self.assertTrue(rows[0]["stored"])
        self.assertTrue(self.store.path(OWNER, sha(data)))
        self.assertEqual(self.read(job, "state.json")["source"]["sha256"], sha(data))

    def test_member_error_does_not_stop_others(self):
        job = self.make_job(make_zip([("a.txt", "ổn"), ("b.exe", "MZ"), ("c.png", "không phải ảnh")]))
        ingest.run_job(self.root, KEY, self.store)
        rows = self.read(job, "manifest.json")
        self.assertEqual(self.read(job, "state.json")["state"], "done")
        self.assertEqual([r["textState"] for r in rows], ["ok", "error", "error"])
        self.assertTrue(rows[1]["error"])
        self.assertFalse(rows[1]["stored"])


if __name__ == "__main__":
    unittest.main()
