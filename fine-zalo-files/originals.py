"""Content-addressed store of original files, one namespace per fine owner.

Layout: <root>/<ownerKey>/<sha[0:2]>/<sha>, metadata in <root>/index.db.
Stdlib only. No HTTP code here: the worker exposes this class.
"""
import hashlib
import hmac
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path

GRACE_SECONDS = 7 * 24 * 3600
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class Originals:
    def __init__(self, root, secret: bytes, quota: int, min_free: int):
        self.root = Path(root)
        self.secret = secret
        self.quota = int(quota)
        self.min_free = int(min_free)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db_path = self.root / "index.db"
        con = self._connect()
        try:
            con.execute(
                "CREATE TABLE IF NOT EXISTS blobs ("
                "owner_key TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,"
                " mime TEXT, name TEXT, refs INTEGER NOT NULL, zero_at REAL,"
                " created_at REAL NOT NULL, PRIMARY KEY(owner_key, sha256))")
        finally:
            con.close()

    def _connect(self):
        con = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        con.execute("PRAGMA busy_timeout=30000")
        return con

    def owner_key(self, fine_owner: str) -> str:
        mac = hmac.new(self.secret, str(fine_owner).encode("utf-8"), hashlib.sha256)
        return mac.hexdigest()[:32]

    def _blob_path(self, okey: str, sha256: str) -> Path:
        return self.root / okey / sha256[:2] / sha256

    @staticmethod
    def _valid(sha256) -> bool:
        return isinstance(sha256, str) and bool(_SHA_RE.match(sha256))

    def _unlink(self, okey: str, sha256: str):
        try:
            self._blob_path(okey, sha256).unlink()
        except OSError:
            pass

    def put(self, fine_owner, src, sha256, name, mime, now=None):
        if not self._valid(sha256):
            raise ValueError("sha256 không hợp lệ")
        now = time.time() if now is None else now
        src = Path(src)
        okey = self.owner_key(fine_owner)
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            try:
                row = con.execute(
                    "SELECT 1 FROM blobs WHERE owner_key=? AND sha256=?",
                    (okey, sha256)).fetchone()
                if row:
                    dest = self._blob_path(okey, sha256)
                    restored = False
                    if not dest.exists() and src.exists():
                        for d in (dest.parent.parent, dest.parent):
                            d.mkdir(mode=0o700, exist_ok=True)
                        os.replace(src, dest)
                        restored = True
                    con.execute(
                        "UPDATE blobs SET refs=refs+1, zero_at=NULL"
                        " WHERE owner_key=? AND sha256=?", (okey, sha256))
                    con.execute("COMMIT")
                    if not restored:
                        try:
                            src.unlink()
                        except OSError:
                            pass
                    return {"stored": True, "new_blob": False, "reason": None}
                size = src.stat().st_size
                used = con.execute(
                    "SELECT COALESCE(SUM(size),0) FROM blobs WHERE owner_key=?",
                    (okey,)).fetchone()[0]
                if used + size > self.quota:
                    con.execute("ROLLBACK")
                    return {"stored": False, "new_blob": False,
                            "reason": "Vượt hạn mức lưu bản gốc của tài khoản."}
                if shutil.disk_usage(self.root).free - size < self.min_free:
                    con.execute("ROLLBACK")
                    return {"stored": False, "new_blob": False,
                            "reason": "Ổ đĩa máy chủ không đủ chỗ trống để lưu bản gốc."}
                dest = self._blob_path(okey, sha256)
                for d in (dest.parent.parent, dest.parent):
                    d.mkdir(mode=0o700, exist_ok=True)
                os.replace(src, dest)
                con.execute(
                    "INSERT INTO blobs(owner_key, sha256, size, mime, name, refs,"
                    " zero_at, created_at) VALUES(?,?,?,?,?,1,NULL,?)",
                    (okey, sha256, size, mime, name, now))
                con.execute("COMMIT")
                return {"stored": True, "new_blob": True, "reason": None}
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
        finally:
            con.close()

    def release(self, fine_owner, sha256, now=None) -> int:
        if not self._valid(sha256):
            return 0
        now = time.time() if now is None else now
        okey = self.owner_key(fine_owner)
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT refs FROM blobs WHERE owner_key=? AND sha256=?",
                (okey, sha256)).fetchone()
            if not row:
                con.execute("COMMIT")
                return 0
            refs = max(0, row[0] - 1)
            con.execute(
                "UPDATE blobs SET refs=?, zero_at=? WHERE owner_key=? AND sha256=?",
                (refs, now if refs == 0 else None, okey, sha256))
            con.execute("COMMIT")
            return refs
        finally:
            con.close()

    def drop_new(self, fine_owner, sha256s):
        """Undo refs added by an aborted pack; delete blobs that reach 0."""
        okey = self.owner_key(fine_owner)
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            for h in sha256s:
                if not self._valid(h):
                    continue
                row = con.execute(
                    "SELECT refs FROM blobs WHERE owner_key=? AND sha256=?",
                    (okey, h)).fetchone()
                if not row:
                    continue
                if row[0] - 1 <= 0:
                    con.execute("DELETE FROM blobs WHERE owner_key=? AND sha256=?",
                                (okey, h))
                    self._unlink(okey, h)
                else:
                    con.execute(
                        "UPDATE blobs SET refs=refs-1 WHERE owner_key=? AND sha256=?",
                        (okey, h))
            con.execute("COMMIT")
        finally:
            con.close()

    def path(self, fine_owner, sha256):
        if not self._valid(sha256):
            return None
        okey = self.owner_key(fine_owner)
        con = self._connect()
        try:
            row = con.execute(
                "SELECT 1 FROM blobs WHERE owner_key=? AND sha256=?",
                (okey, sha256)).fetchone()
        finally:
            con.close()
        if not row:
            return None
        p = self._blob_path(okey, sha256)
        return p if p.exists() else None

    def refs(self, fine_owner, sha256):
        """Số tham chiếu hiện tại của bản gốc, hoặc None khi chưa có."""
        if not self._valid(sha256):
            return None
        con = self._connect()
        try:
            row = con.execute("SELECT refs FROM blobs WHERE owner_key=? AND sha256=?",
                              (self.owner_key(fine_owner), sha256)).fetchone()
        finally:
            con.close()
        return row[0] if row else None

    def usage(self, fine_owner):
        okey = self.owner_key(fine_owner)
        con = self._connect()
        try:
            b, n = con.execute(
                "SELECT COALESCE(SUM(size),0), COUNT(*) FROM blobs WHERE owner_key=?",
                (okey,)).fetchone()
        finally:
            con.close()
        return {"bytes": b, "files": n, "quota": self.quota}

    def sweep(self, now=None) -> int:
        now = time.time() if now is None else now
        cutoff = now - GRACE_SECONDS
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            rows = con.execute(
                "SELECT owner_key, sha256 FROM blobs"
                " WHERE refs=0 AND zero_at IS NOT NULL AND zero_at<=?",
                (cutoff,)).fetchall()
            for okey, h in rows:
                con.execute("DELETE FROM blobs WHERE owner_key=? AND sha256=?",
                            (okey, h))
                self._unlink(okey, h)
            con.execute("COMMIT")
        finally:
            con.close()
        return len(rows)
