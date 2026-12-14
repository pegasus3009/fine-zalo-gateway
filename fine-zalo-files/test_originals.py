import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import originals
from originals import Originals

DAY = 86400


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class OriginalsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "originals"
        self.incoming = Path(self._tmp.name) / "incoming"
        self.incoming.mkdir()
        self.store = Originals(self.root, b"secret", quota=1000, min_free=0)

    def src(self, data: bytes, name="f.bin") -> Path:
        p = self.incoming / f"{name}-{len(list(self.incoming.iterdir()))}"
        p.write_bytes(data)
        return p

    def put(self, data: bytes, owner="o1", store=None):
        s = store or self.store
        return s.put(owner, self.src(data), sha(data), "a.txt", "text/plain")

    def refs(self, owner, h):
        import sqlite3
        con = sqlite3.connect(self.root / "index.db")
        try:
            row = con.execute(
                "SELECT refs FROM blobs WHERE owner_key=? AND sha256=?",
                (self.store.owner_key(owner), h)).fetchone()
        finally:
            con.close()
        return row[0] if row else None

    def test_owner_key_is_32_hex(self):
        k = self.store.owner_key("o1")
        self.assertEqual(len(k), 32)
        int(k, 16)
        self.assertNotEqual(k, self.store.owner_key("o2"))

    def test_put_moves_file_and_layout(self):
        data = b"hello"
        s = self.src(data)
        r = self.store.put("o1", s, sha(data), "a.txt", "text/plain")
        self.assertTrue(r["stored"])
        self.assertTrue(r["new_blob"])
        self.assertIsNone(r["reason"])
        self.assertFalse(s.exists())
        p = self.store.path("o1", sha(data))
        self.assertEqual(
            p, self.root / self.store.owner_key("o1") / sha(data)[:2] / sha(data))
        self.assertEqual(p.read_bytes(), data)
        self.assertEqual(os.stat(p.parent).st_mode & 0o777, 0o700)

    def test_put_twice_same_content_one_blob_refs_2(self):
        data = b"same"
        s1, s2 = self.src(data), self.src(data)
        r1 = self.store.put("o1", s1, sha(data), "a", "t")
        r2 = self.store.put("o1", s2, sha(data), "b", "t")
        self.assertTrue(r1["new_blob"])
        self.assertTrue(r2["stored"])
        self.assertFalse(r2["new_blob"])
        self.assertEqual(self.refs("o1", sha(data)), 2)
        self.assertFalse(s2.exists())
        self.assertEqual(self.store.usage("o1")["files"], 1)

    def test_put_over_quota_returns_not_stored_with_reason(self):
        self.put(b"x" * 600)
        r = self.put(b"y" * 600)
        self.assertFalse(r["stored"])
        self.assertIn("hạn mức", r["reason"])
        self.assertIsNone(self.store.path("o1", sha(b"y" * 600)))

    def test_min_free_blocks_store(self):
        store = Originals(self.root, b"secret", quota=10**9, min_free=1000)
        fake = mock.Mock(free=1500)
        with mock.patch.object(originals.shutil, "disk_usage", return_value=fake):
            r = self.put(b"z" * 600, store=store)
        self.assertFalse(r["stored"])
        self.assertTrue(r["reason"])
        self.assertIsNone(store.path("o1", sha(b"z" * 600)))
        with mock.patch.object(originals.shutil, "disk_usage",
                               return_value=mock.Mock(free=10**6)):
            r = self.put(b"z" * 600, store=store)
        self.assertTrue(r["stored"])

    def test_drop_new_keeps_blob_used_by_older_document(self):
        old, new = b"old", b"new"
        self.put(old)
        self.put(old)  # refs=2 (older doc + this pack)
        self.put(new)
        self.store.drop_new("o1", [sha(old), sha(new)])
        self.assertEqual(self.refs("o1", sha(old)), 1)
        self.assertTrue(self.store.path("o1", sha(old)).exists())
        self.assertIsNone(self.store.path("o1", sha(new)))
        self.assertIsNone(self.refs("o1", sha(new)))

    def test_release_then_sweep_after_7_days_deletes(self):
        data = b"bye"
        self.put(data)
        p = self.store.path("o1", sha(data))
        self.assertEqual(self.store.release("o1", sha(data)), 0)
        self.assertEqual(self.store.sweep(now=time_now() + 7 * DAY + 5), 1)
        self.assertFalse(p.exists())
        self.assertIsNone(self.store.path("o1", sha(data)))
        self.assertEqual(self.store.usage("o1")["bytes"], 0)

    def test_sweep_before_7_days_keeps(self):
        data = b"stay"
        self.put(data)
        self.store.release("o1", sha(data))
        self.assertEqual(self.store.sweep(now=time_now() + 6 * DAY), 0)
        self.assertTrue(self.store.path("o1", sha(data)).exists())

    def test_sweep_never_deletes_referenced(self):
        data = b"live"
        self.put(data)
        self.assertEqual(self.store.sweep(now=time_now() + 30 * DAY), 0)
        self.assertTrue(self.store.path("o1", sha(data)).exists())

    def test_reput_after_release_cancels_zero_at(self):
        data = b"again"
        self.put(data)
        self.store.release("o1", sha(data))
        self.put(data)
        self.assertEqual(self.refs("o1", sha(data)), 1)
        self.assertEqual(self.store.sweep(now=time_now() + 30 * DAY), 0)

    def test_owner_keys_isolate_usage(self):
        self.put(b"a" * 500, owner="o1")
        r = self.put(b"a" * 500, owner="o2")
        self.assertTrue(r["new_blob"])
        self.assertEqual(self.store.usage("o1"),
                         {"bytes": 500, "files": 1, "quota": 1000})
        self.assertEqual(self.store.usage("o2")["bytes"], 500)
        self.assertEqual(self.store.usage("o3")["files"], 0)

    def test_rejects_bad_sha(self):
        s = self.src(b"q")
        with self.assertRaises(ValueError):
            self.store.put("o1", s, "../../etc/passwd", "a", "t")
        self.assertIsNone(self.store.path("o1", "../x"))

    def test_dedup_put_restores_missing_blob_file(self):
        data = b"lost"
        self.put(data)
        self.store.path("o1", sha(data)).unlink()
        r = self.put(data)
        self.assertTrue(r["stored"])
        p = self.store.path("o1", sha(data))
        self.assertIsNotNone(p)
        self.assertEqual(p.read_bytes(), data)
        self.assertEqual(self.refs("o1", sha(data)), 2)

    def _assert_locked_during_unlink(self, trigger, data):
        h = sha(data)
        seen = []
        real = self.store._unlink

        def spy(okey, sha256):
            import sqlite3
            con = sqlite3.connect(self.root / "index.db", timeout=0.05,
                                  isolation_level=None)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    con.execute("BEGIN IMMEDIATE")
                seen.append(True)
            finally:
                con.close()
            real(okey, sha256)

        self.store._unlink = spy
        trigger(h)
        self.assertEqual(seen, [True])

    def test_drop_new_unlinks_while_lock_held(self):
        data = b"d1"
        self.put(data)
        self._assert_locked_during_unlink(
            lambda h: self.store.drop_new("o1", [h]), data)
        self.assertIsNone(self.store.path("o1", sha(data)))

    def test_sweep_unlinks_while_lock_held(self):
        data = b"s1"
        self.put(data)
        self.store.release("o1", sha(data))
        self._assert_locked_during_unlink(
            lambda h: self.store.sweep(now=time_now() + 8 * DAY), data)
        self.assertIsNone(self.store.path("o1", sha(data)))

    def test_unlink_oserror_does_not_break_sweep(self):
        data = b"s2"
        self.put(data)
        self.store.release("o1", sha(data))
        with mock.patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertEqual(self.store.sweep(now=time_now() + 8 * DAY), 1)


def time_now():
    import time
    return time.time()


if __name__ == "__main__":
    unittest.main()
