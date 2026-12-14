import hashlib
import io
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path

from processor import FileError
from unpack import unpack_zip


def make_zip(entries, compression=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as z:
        for name, data in entries:
            z.writestr(name, data)
    return buf.getvalue()


def raw_name_zip(raw_name: bytes, data=b"hello"):
    """ZIP whose stored name bytes are exactly raw_name, with the UTF-8 flag off."""
    placeholder = "X" * len(raw_name)
    blob = make_zip([(placeholder, data)])
    assert placeholder.encode() in blob
    return blob.replace(placeholder.encode(), raw_name)


class UnpackTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dest = self.root / "out"

    def run_zip(self, blob, **kw):
        src = self.root / "in.zip"
        src.write_bytes(blob)
        return unpack_zip(src, self.dest, **kw)

    def test_unpack_streams_members_to_disk_with_sha256(self):
        a, b = b"alpha" * 100, b"beta text"
        members = self.run_zip(make_zip([("docs/a.txt", a), ("b.pdf", b), ("emptydir/", b"")]))
        self.assertEqual([m.path for m in members], ["docs/a.txt", "b.pdf"])
        self.assertEqual(members[0].sha256, hashlib.sha256(a).hexdigest())
        self.assertEqual(members[0].sha256, members[0].sha256.lower())
        self.assertEqual(members[0].size, len(a))
        self.assertEqual(members[0].file.read_bytes(), a)
        self.assertEqual(members[1].file.read_bytes(), b)
        self.assertTrue(all(m.error is None for m in members))
        for m in members:
            self.assertEqual(m.file.parent, self.dest)
            self.assertNotIn("a.txt", m.file.name)

    def test_zip_slip_and_absolute_and_symlink_rejected(self):
        for name in ("../evil.txt", "/abs.txt", "a/../../x.txt", "a\\b.txt"):
            with self.assertRaises(FileError, msg=name):
                self.run_zip(make_zip([("ok.txt", b"x"), (name, b"y")]))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            info = zipfile.ZipInfo("link.txt")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, "target.txt")
        with self.assertRaises(FileError):
            self.run_zip(buf.getvalue())

    def test_encrypted_zip_rejected(self):
        blob = make_zip([("secret.txt", b"x")])
        # Set the "encrypted" general-purpose bit in local and central headers.
        blob = blob.replace(b"PK\x03\x04\x14\x00\x00\x00", b"PK\x03\x04\x14\x00\x01\x00")
        blob = blob.replace(b"PK\x01\x02\x14\x03\x14\x00\x00\x00", b"PK\x01\x02\x14\x03\x14\x00\x01\x00")
        self.assertIn(1, [e.flag_bits & 1 for e in zipfile.ZipFile(io.BytesIO(blob)).infolist()])
        with self.assertRaises(FileError) as ctx:
            self.run_zip(blob)
        self.assertIn("ZIP có mật khẩu, anh/chị gửi bản không mật khẩu", str(ctx.exception))

    def test_ratio_over_100_rejected(self):
        with self.assertRaises(FileError) as ctx:
            self.run_zip(make_zip([("zeros.txt", b"\0" * 2_000_000)]))
        self.assertIn("100", str(ctx.exception))

    def test_over_total_size_rejected(self):
        with self.assertRaises(FileError):
            self.run_zip(make_zip([("a.txt", b"abc" * 100), ("b.txt", b"d" * 400)]), max_total=500, max_ratio=10000)

    def test_over_500_files_rejected_with_count(self):
        blob = make_zip([(f"f{i}.txt", b"x") for i in range(501)])
        with self.assertRaises(FileError) as ctx:
            self.run_zip(blob)
        self.assertIn("501", str(ctx.exception))
        self.assertIn("500", str(ctx.exception))

    def test_nested_one_level_unpacked_two_levels_rejected(self):
        inner = make_zip([("a.pdf", b"inner pdf")])
        members = self.run_zip(make_zip([("con.zip", inner), ("top.txt", b"top")]))
        self.assertEqual(sorted(m.path for m in members), ["con.zip/a.pdf", "top.txt"])
        nested = next(m for m in members if m.path == "con.zip/a.pdf")
        self.assertEqual(nested.file.read_bytes(), b"inner pdf")
        self.assertEqual(nested.sha256, hashlib.sha256(b"inner pdf").hexdigest())
        deeper = make_zip([("x.zip", make_zip([("y.txt", b"y")]))])
        with self.assertRaises(FileError):
            self.run_zip(make_zip([("con.zip", deeper)]))

    def test_vietnamese_names_cp437_flag_and_utf8_flag_both_decode(self):
        want = "Kế hoạch.pdf"
        # UTF-8 flag set (zipfile does this for non-ASCII names).
        m = self.run_zip(make_zip([(want, b"1")]))
        self.assertEqual(m[0].path, want)
        # UTF-8 bytes stored WITHOUT the flag (common in Windows/Mac tools).
        m = self.run_zip(raw_name_zip(want.encode("utf-8")))
        self.assertEqual(m[0].path, want)
        # Genuine cp437 bytes: kept as cp437.
        m = self.run_zip(raw_name_zip("Báo cáo.pdf".encode("cp437")))
        self.assertEqual(m[0].path, "Báo cáo.pdf")
        # Decomposed input is normalized to NFC.
        import unicodedata
        m = self.run_zip(make_zip([(unicodedata.normalize("NFD", want), b"1")]))
        self.assertEqual(m[0].path, want)

    def test_executable_member_marked_error_others_ok(self):
        members = self.run_zip(make_zip([("run.exe", b"MZ"), ("ok.txt", b"fine"), ("tool.sh", b"#!/bin/sh")]))
        by = {m.path: m for m in members}
        self.assertIsNotNone(by["run.exe"].error)
        self.assertIsNotNone(by["tool.sh"].error)
        self.assertIsNone(by["ok.txt"].error)
        self.assertEqual(by["ok.txt"].file.read_bytes(), b"fine")
        self.assertIsNone(by["run.exe"].file)

    def test_failure_leaves_no_files_behind(self):
        with self.assertRaises(FileError):
            self.run_zip(make_zip([("ok.txt", b"x"), ("../bad.txt", b"y")]))
        self.assertEqual(list(self.dest.glob("*")) if self.dest.exists() else [], [])


if __name__ == "__main__":
    unittest.main()
