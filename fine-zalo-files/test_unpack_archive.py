"""RAR (RAR4, RAR5), 7z, TAR, TAR.GZ qua libarchive: cùng quy tắc an toàn với ZIP (test_unpack.py).

fixtures/: rar5*.rar tạo bằng RAR 7.00 (-ma5; -p mật khẩu dữ liệu, -hp mật khẩu cả tiêu đề, -ol liên kết);
*.7z tạo bằng 7-Zip 23.01; libarchive-rar4-*.rar lấy từ bộ kiểm thử của libarchive v3.6.2 (BSD-2):
test_read_format_rar.rar (có liên kết), test_read_format_rar_encryption_data.rar (mật khẩu),
test_read_format_rar_multi_lzss_blocks.rar (20 MB từ 19 KB). RAR 7 không còn tạo được RAR4, nên RAR4 thường
được dựng ngay trong test bằng make_rar4 (khối "store" theo đặc tả RAR 2.9; đã kiểm bằng "rar t").
"""
import hashlib
import gzip
import io
import struct
import tarfile
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from processor import FileError
from unpack import BAD_ARCHIVE, ENCRYPTED_ARCHIVE, archive_kind, unpack_archive

FIX = Path(__file__).resolve().parent / "fixtures"


def _block(head_type, flags, body):
    head = struct.pack("<BHH", head_type, flags, 7 + len(body)) + body
    return struct.pack("<H", zlib.crc32(head) & 0xFFFF) + head


def make_rar4(entries):
    """RAR4 "store": entries (name, data[, unix mode])."""
    out = b"Rar!\x1a\x07\x00" + _block(0x73, 0, b"\0" * 6)
    for item in entries:
        name, data, mode = (tuple(item) + (0o100644,))[:3]
        name = name.encode() if isinstance(name, str) else name
        data = data.encode() if isinstance(data, str) else data
        flags = 0x8000 | (0xE0 if (mode & 0o170000) == 0o040000 else 0)
        body = struct.pack("<IIBIIBBHI", len(data), len(data), 3, zlib.crc32(data), 0x5A210000, 20, 0x30, len(name), mode) + name
        out += _block(0x74, flags, body) + data
    return out + _block(0x7B, 0x4000, b"")


def make_zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries:
            z.writestr(name, data)
    return buf.getvalue()


def make_tar(entries, gz=False):
    """entries: (name, data) hoặc TarInfo đã dựng sẵn (liên kết, thiết bị)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz" if gz else "w", format=tarfile.USTAR_FORMAT) as t:
        for item in entries:
            if isinstance(item, tarfile.TarInfo):
                t.addfile(item)
                continue
            name, data = item
            data = data.encode() if isinstance(data, str) else data
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


class UnpackArchiveTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.runs = 0

    def fresh(self):
        self.runs += 1
        self.dest = self.root / f"out{self.runs}"
        return self.dest

    def run_blob(self, blob, kind, **kw):
        src = self.root / "in.bin"
        src.write_bytes(blob)
        return unpack_archive(src, self.fresh(), kind, **kw)

    def run_fixture(self, name, **kw):
        return unpack_archive(FIX / name, self.fresh(), archive_kind(name), **kw)

    def assert_rejected(self, fn, text=None):
        with self.assertRaises(FileError) as ctx:
            fn()
        if text:
            self.assertIn(text, str(ctx.exception))
        self.assertEqual(list(self.dest.glob("*")) if self.dest.exists() else [], [])
        return str(ctx.exception)

    def test_archive_kind(self):
        for name, kind in (("a.zip", "zip"), ("A.RAR", "rar"), ("x.7z", "7z"), ("b.tar", "tar"), ("c.tar.gz", "tgz"),
                           ("d.TGZ", "tgz"), ("e.gz", None), ("f.pdf", None), ("rar", None)):
            self.assertEqual(archive_kind(name), kind, name)

    def test_rar5_members_vietnamese_name_and_nested_zip(self):
        members = self.run_fixture("rar5.rar")
        by = {m.path: m for m in members}
        self.assertEqual(sorted(by), sorted(["a.txt", "thu/Kế hoạch.txt", "con.zip/b.txt"]))
        self.assertEqual(by["a.txt"].file.read_bytes(), "Xin chào từ RAR".encode())
        self.assertEqual(by["a.txt"].sha256, sha("Xin chào từ RAR".encode()))
        self.assertEqual(by["thu/Kế hoạch.txt"].file.read_bytes(), "Nội dung con".encode())
        self.assertEqual(by["con.zip/b.txt"].file.read_bytes(), b"Trong ZIP con")
        for m in members:
            self.assertIsNone(m.error)
            self.assertEqual(m.file.parent, self.dest)
            self.assertEqual(m.size, m.file.stat().st_size)
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()), sorted(m.file.name for m in members))  # không còn tệp trung gian

    def test_rar4_store_members(self):
        blob = make_rar4([("a.txt", "Xin chao RAR4"), ("thu", b"", 0o40755), ("thu/b.pdf", "pdf"), ("run.exe", "MZ"), ("rong.txt", b"")])
        members = self.run_blob(blob, "rar")
        by = {m.path: m for m in members}
        self.assertEqual(list(by), ["a.txt", "thu/b.pdf", "run.exe", "rong.txt"])
        self.assertEqual(by["a.txt"].file.read_bytes(), b"Xin chao RAR4")
        self.assertEqual(by["thu/b.pdf"].sha256, sha(b"pdf"))
        self.assertIn("chạy được", by["run.exe"].error)
        self.assertEqual(by["rong.txt"].error, "Tệp rỗng.")

    def test_7z_members_and_nested_zip(self):
        members = self.run_fixture("7z.7z")
        by = {m.path: m for m in members}
        self.assertEqual(sorted(by), sorted(["a.txt", "thu/Kế hoạch.txt", "con.zip/b.txt"]))
        self.assertEqual(by["thu/Kế hoạch.txt"].file.read_bytes(), "Nội dung con".encode())

    def test_nested_rar_inside_rar_and_7z(self):
        for name in ("rar5-nested.rar", "7z-nested.7z"):
            with self.subTest(name=name):
                members = self.run_fixture(name)
                by = {m.path: m for m in members}
                self.assertEqual(sorted(by), ["a.txt", "inner.rar/a.txt", "inner.rar/thu/Kế hoạch.txt"])
                self.assertEqual(by["inner.rar/a.txt"].file.read_bytes(), "Xin chào từ RAR".encode())

    def test_rar_inside_zip_is_unpacked_one_level(self):
        members = self.run_blob(make_zip([("con.rar", make_rar4([("a.txt", "trong rar")])), ("top.txt", "top")]), "zip")
        self.assertEqual(sorted(m.path for m in members), ["con.rar/a.txt", "top.txt"])

    def test_nesting_two_levels_rejected(self):
        # rar5.rar chứa con.zip: đặt nó trong một gói khác là 2 tầng.
        self.assert_rejected(lambda: self.run_blob(make_rar4([("inner.rar", (FIX / "rar5.rar").read_bytes())]), "rar"), "lồng nhau quá 1 tầng")
        two = make_rar4([("x.7z", (FIX / "7z.7z").read_bytes())])
        self.assert_rejected(lambda: self.run_blob(make_zip([("con.rar", two)]), "zip"))
        self.assert_rejected(lambda: self.run_blob(make_rar4([("con.zip", make_zip([("y.zip", make_zip([("z.txt", "z")]))]))]), "rar"))
        self.assert_rejected(lambda: self.run_blob(make_rar4([("con.rar", two)]), "rar"), "lồng nhau quá 1 tầng")

    def test_links_and_devices_rejected(self):
        self.assert_rejected(lambda: self.run_fixture("rar5-link.rar"), "liên kết không an toàn")
        self.assert_rejected(lambda: self.run_fixture("libarchive-rar4-symlink.rar"), "liên kết không an toàn")
        self.assert_rejected(lambda: self.run_blob(make_rar4([("a.txt", "x"), ("l", "a.txt", 0o120777)]), "rar"))
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE):
            info = tarfile.TarInfo("dev")
            info.type, info.linkname = kind, "a.txt"
            with self.subTest(kind=kind):
                self.assert_rejected(lambda: self.run_blob(make_tar([("a.txt", "x"), info]), "tar"), "không an toàn")

    def test_path_traversal_absolute_and_duplicate_names_rejected(self):
        for name in ("../evil.txt", "/abs.txt", "a/../../x.txt", "a\\b.txt", "c:x.txt"):
            with self.subTest(name=name):
                self.assert_rejected(lambda: self.run_blob(make_tar([("ok.txt", "x"), (name, "y")]), "tar"), "không an toàn")
        # Đọc RAR4, libarchive đổi "\\" thành "/": "..\\x" thành "../x" và vẫn bị chặn.
        for name in ("../evil.txt", "/abs.txt", "a/../../x.txt", "..\\evil.txt", "c:x.txt"):
            with self.subTest(rar4=name):
                self.assert_rejected(lambda: self.run_blob(make_rar4([("ok.txt", "x"), (name, "y")]), "rar"), "không an toàn")
        self.assert_rejected(lambda: self.run_blob(make_tar([("a.txt", "x"), ("A.TXT", "y")]), "tar"), "trùng")

    def test_tar_dot_slash_prefix_is_harmless(self):
        root = tarfile.TarInfo("./")
        root.type = tarfile.DIRTYPE
        members = self.run_blob(make_tar([root, ("./a.txt", "một"), ("./thu/b.txt", "hai")], gz=True), "tgz")
        self.assertEqual([m.path for m in members], ["a.txt", "thu/b.txt"])

    def test_encrypted_archives_rejected_with_clear_error(self):
        for name in ("7z-pass.7z", "7z-hpass.7z", "rar5-hpass.rar", "libarchive-rar4-encrypted.rar"):
            with self.subTest(name=name):
                self.assert_rejected(lambda: self.run_fixture(name), ENCRYPTED_ARCHIVE)
        # RAR5 chỉ mã hóa dữ liệu (-p, mặc định của WinRAR): libarchive không báo cờ mã hóa, unpack.py tự đọc tiêu đề RAR5.
        # -m0 với cỡ bội số 16 từng "giải" ra bản mã AES như tệp thường; cỡ lẻ từng báo nhầm "vượt dung lượng".
        for name in ("rar5-pass.rar", "rar5-pass-m0-16.rar", "rar5-pass-m0-odd.rar", "rar5-pass-m3.rar"):
            with self.subTest(name=name):
                self.assertEqual(self.assert_rejected(lambda: self.run_fixture(name)), ENCRYPTED_ARCHIVE)
        # Gói RAR5 có mật khẩu lồng trong ZIP cũng bị chặn.
        self.assert_rejected(lambda: self.run_blob(make_zip([("con.rar", (FIX / "rar5-pass-m0-16.rar").read_bytes())]), "zip"), ENCRYPTED_ARCHIVE)

    def test_rar5_header_walk_does_not_flag_plain_archives(self):
        import unpack
        for name in ("rar5.rar", "rar5-nested.rar", "rar5-link.rar", "rar5-zeros.rar", "rar5-solid-bomb.rar"):
            self.assertFalse(unpack._rar5_encrypted(FIX / name), name)
        for name in ("rar5-pass.rar", "rar5-pass-m0-16.rar", "rar5-pass-m0-odd.rar", "rar5-pass-m3.rar", "rar5-hpass.rar"):
            self.assertTrue(unpack._rar5_encrypted(FIX / name), name)

    def test_ratio_over_100_rejected(self):
        for name in ("rar5-zeros.rar", "7z-zeros.7z", "libarchive-rar4-ratio.rar"):
            with self.subTest(name=name):
                self.assert_rejected(lambda: self.run_fixture(name), "tỷ lệ nén tối đa 100 lần")
        self.assert_rejected(lambda: self.run_blob(make_tar([("zeros.txt", b"\0" * 3_000_000)], gz=True), "tgz"), "tỷ lệ nén")

    def test_streaming_guards_hold_when_sizes_are_not_declared(self):
        import unpack
        lib = unpack._lib()
        with mock.patch.object(lib, "size_is_set", lambda entry: 0):
            self.assert_rejected(lambda: self.run_fixture("rar5-zeros.rar"), "tỷ lệ nén tối đa 100 lần")
            self.assert_rejected(lambda: self.run_blob(make_tar([("a.txt", "a" * 300), ("b.txt", "b" * 300)]), "tar", max_total=500),
                                 "dung lượng giải nén tối đa")
            members = self.run_fixture("7z.7z")
            self.assertEqual(sorted(m.path for m in members), sorted(["a.txt", "thu/Kế hoạch.txt", "con.zip/b.txt"]))
            self.assertTrue(all(m.error is None and m.size for m in members))

    def test_solid_bomb_rejected_before_decompressing(self):
        # 87 KB RAR5 đặc (-s) chứa 2 tệp 0 x 1 GB: lượt 1 phải dừng ở tiêu đề đầu, không giải nén để bỏ qua dữ liệu.
        import time
        start = time.monotonic()
        self.assert_rejected(lambda: self.run_fixture("rar5-solid-bomb.rar"), "tỷ lệ nén tối đa 100 lần")
        self.assert_rejected(lambda: self.run_fixture("rar5-solid-bomb.rar", max_ratio=10 ** 9), "dung lượng giải nén tối đa")
        self.assertLess(time.monotonic() - start, 1.0)

    def test_pass_one_bounds_entries_without_declared_size(self):
        # Không có cỡ khai báo: lượt 1 tự đếm khi đọc bỏ, dừng ngay khi vượt giới hạn.
        import time
        import unpack
        lib = unpack._lib()
        start = time.monotonic()
        with mock.patch.object(lib, "size_is_set", lambda entry: 0):
            self.assert_rejected(lambda: self.run_fixture("rar5-solid-bomb.rar"), "tỷ lệ nén tối đa 100 lần")
        self.assertLess(time.monotonic() - start, 1.5)

    def test_negative_declared_size_rejected(self):
        import unpack
        lib = unpack._lib()
        with mock.patch.object(lib, "size", lambda entry: -5):
            self.assert_rejected(lambda: self.run_fixture("7z.7z"), BAD_ARCHIVE)

    def test_unexpected_next_header_code_is_bad_archive(self):
        import unpack
        lib = unpack._lib()
        with mock.patch.object(lib, "next_header", lambda archive, entry: -10):  # ARCHIVE_RETRY
            self.assert_rejected(lambda: self.run_fixture("7z.7z"), BAD_ARCHIVE)

    def test_missing_libarchive_is_reported_as_server_problem(self):
        import unpack
        with mock.patch.object(unpack, "_LIB", None), mock.patch.object(unpack, "_Lib", side_effect=OSError("no lib")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            message = self.assert_rejected(lambda: self.run_fixture("7z.7z"))
        self.assertEqual(message, unpack.NO_LIBARCHIVE)
        self.assertIn("libarchive", err.getvalue())
        self.assertEqual(len(self.run_fixture("7z.7z")), 3)  # thư viện thật vẫn dùng được sau đó

    def test_reader_frees_handles_when_open_fails(self):
        import unpack
        lib = unpack._lib()
        freed = []
        real_free, real_entry_free = lib.read_free, lib.entry_free
        with mock.patch.object(lib, "read_free", lambda a: freed.append("archive") or real_free(a)), \
                mock.patch.object(lib, "entry_free", lambda e: freed.append("entry") or real_entry_free(e)):
            with self.assertRaises(FileError):
                unpack._Reader(self.root / "khong-co.rar", ("rar5", "none"))
        self.assertEqual(sorted(freed), ["archive", "entry"])

    def test_over_total_size_and_file_count_rejected(self):
        self.assert_rejected(lambda: self.run_blob(make_tar([("a.txt", "a" * 300), ("b.txt", "b" * 300)]), "tar", max_total=500),
                             "dung lượng giải nén tối đa")
        message = self.assert_rejected(lambda: self.run_blob(make_tar([(f"f{i}.txt", "x") for i in range(501)]), "tar"))
        self.assertIn("500", message)
        self.assertEqual(len(self.run_blob(make_tar([(f"f{i}.txt", "x") for i in range(500)]), "tar")), 500)

    def test_corrupt_or_unknown_archive_rejected_and_cleaned(self):
        good = (FIX / "rar5.rar").read_bytes()
        self.assert_rejected(lambda: self.run_blob(good[:200], "rar"), None)
        self.assert_rejected(lambda: self.run_blob(b"not an archive at all" * 40, "rar"), BAD_ARCHIVE)
        self.assert_rejected(lambda: self.run_blob((FIX / "7z.7z").read_bytes()[:-40], "7z"), BAD_ARCHIVE)
        self.assert_rejected(lambda: self.run_blob(b"Rar!\x1a\x07\x01\x00" + bytes(range(256)), "rar"), BAD_ARCHIVE)

    def test_zip_bytes_with_rar_name_unpacked_as_zip(self):
        members = self.run_blob(make_zip([("a.txt", "zip that")]), "rar")
        self.assertEqual([m.path for m in members], ["a.txt"])


if __name__ == "__main__":
    unittest.main()
