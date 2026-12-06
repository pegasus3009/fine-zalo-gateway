"""Durable local document jobs. Private files, never telemetry or outbound requests."""
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager

import native_processor as p

CHUNK_CHARS = 60000
MAX_JOB_TEXT = 2000000
JOB_SECONDS = 120
MAX_JOBS = 100
RETENTION_SECONDS = 72 * 3600


class Jobs:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.path = self.root / 'jobs.sqlite3'
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL,
                    size INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                    error TEXT, created REAL NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS units (
                    job TEXT NOT NULL, seq INTEGER NOT NULL, label TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', text TEXT NOT NULL DEFAULT '',
                    chars INTEGER NOT NULL DEFAULT 0, error TEXT, ocr INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(job, seq));
            ''')
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA secure_delete=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def folder(self, key):
        if not isinstance(key, str) or not re.fullmatch(r'[a-f0-9]{64}', key):
            raise p.FileError('Mã tác vụ không hợp lệ.')
        return self.root / key

    def create(self, key, name, data):
        folder = self.folder(key)
        limit = p.size_limit(p.safe_name(name))
        if not data or len(data) > limit:
            raise p.FileError(p.size_error(limit))
        checksum = hashlib.sha256(data).hexdigest()
        self.prune()
        folder.mkdir(mode=0o700, exist_ok=True)
        # This lock also serializes upload with restart/continue.
        with (folder / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                old = db.execute('SELECT * FROM jobs WHERE id=?', (key,)).fetchone()
                if old:
                    if old['checksum'] != checksum or old['name'] != name:
                        raise p.FileError('Mã tác vụ đã gắn với tệp khác; không ghi đè.')
                    return self.status(key)
                if db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] >= MAX_JOBS:
                    raise p.FileError('Bộ đọc đạt giới hạn 100 tác vụ lưu trong 72 giờ; chưa nhận tệp mới.')
                target = folder / 'source'
                with target.open('wb') as out:
                    os.chmod(target, 0o600)
                    out.write(data); out.flush(); os.fsync(out.fileno())
                now = time.time()
                db.execute('INSERT INTO jobs(id,name,checksum,size,created,updated) VALUES(?,?,?,?,?,?)',
                           (key, name, checksum, len(data), now, now))
                if p.classified(name):
                    db.execute("UPDATE jobs SET state='blocked',error='Tên tệp có dấu MẬT; không đọc/OCR.' WHERE id=?", (key,))
        return self.status(key)

    def status(self, key):
        self.folder(key)
        with self.connect() as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (key,)).fetchone()
            if not job:
                raise p.FileError('Không tìm thấy tác vụ tệp.')
            units = [dict(row) for row in db.execute(
                'SELECT seq,label,state,chars,error,ocr FROM units WHERE job=? ORDER BY seq', (key,))]
        return {'jobId': key, 'fileName': job['name'], 'checksum': job['checksum'],
                'size': job['size'], 'state': job['state'], 'error': job['error'],
                'total': len(units), 'completed': sum(u['state'] == 'done' for u in units),
                'characters': sum(u['chars'] for u in units), 'units': units}

    def run(self, key, action='continue', after_unit=None):
        if action not in ('continue', 'retry_failed', 'restart'):
            raise p.FileError('Lệnh tác vụ không hợp lệ.')
        folder = self.folder(key)
        with (folder / 'lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return self.status(key)
            with self.connect() as db:
                job = db.execute('SELECT * FROM jobs WHERE id=?', (key,)).fetchone()
                if not job:
                    raise p.FileError('Không tìm thấy tác vụ tệp.')
                if job['state'] == 'blocked':
                    raise p.FileError('Tài liệu có dấu MẬT bị chặn; không đọc/OCR tiếp.')
                if job['state'] == 'done' and action != 'restart':
                    return self.status(key)
                if action == 'restart':
                    db.execute('DELETE FROM units WHERE job=?', (key,))
                    for output in folder.glob('result.*'):
                        output.unlink()
                db.execute("UPDATE units SET state='pending',error=NULL WHERE job=? AND state='processing'", (key,))
                if action == 'retry_failed':
                    db.execute("UPDATE units SET state='pending',error=NULL WHERE job=? AND state='failed'", (key,))
                db.execute("UPDATE jobs SET state='processing',error=NULL,updated=? WHERE id=?", (time.time(), key))
            data = (folder / 'source').read_bytes()
            if hashlib.sha256(data).hexdigest() != job['checksum']:
                self.fail(key, 'failed', 'Checksum tệp không khớp; không tiếp tục.')
                return self.status(key)
            deadline = time.monotonic() + JOB_SECONDS
            try:
                with tempfile.TemporaryDirectory(prefix='fine-job-') as tmp:
                    work = Path(tmp)
                    units = p.document_units(job['name'], data, work, deadline, CHUNK_CHARS)
                    # Manifest is committed before executing a page/chunk.
                    with self.connect() as db:
                        prior = db.execute('SELECT label FROM units WHERE job=? ORDER BY seq', (key,)).fetchall()
                        if prior and [row['label'] for row in prior] != [label for label, _ in units]:
                            raise p.FileError('Cách chia phần đã thay đổi; chọn Đọc lại từ đầu, không ghép với phần cũ.')
                        for seq, (label, _reader) in enumerate(units):
                            db.execute('INSERT OR IGNORE INTO units(job,seq,label) VALUES(?,?,?)', (key, seq, label))
                    for seq, (_label, reader) in enumerate(units):
                        with self.connect() as db:
                            unit = db.execute('SELECT state FROM units WHERE job=? AND seq=?', (key, seq)).fetchone()
                        if unit['state'] in ('done', 'failed'):
                            continue
                        if time.monotonic() >= deadline:
                            self.fail(key, 'paused', 'Hết 120 giây lượt đọc; Tiếp tục từ phần chưa xong.')
                            return self.status(key)
                        with self.connect() as db:
                            db.execute("UPDATE units SET state='processing' WHERE job=? AND seq=?", (key, seq))
                        try:
                            text, used_ocr = reader()
                            if p.classified(text):
                                self.fail(key, 'blocked', 'Tài liệu có dấu MẬT bị chặn; không trả chữ hoặc tệp.')
                                return self.status(key)
                            if not text.strip():
                                raise p.FileError('Phần không có văn bản đọc được.')
                            with self.connect() as db:
                                count = db.execute('SELECT COALESCE(SUM(chars),0) FROM units WHERE job=?', (key,)).fetchone()[0]
                                if count + len(text) > MAX_JOB_TEXT:
                                    raise p.FileError('Tác vụ vượt 2.000.000 ký tự; không tự cắt.')
                                db.execute("UPDATE units SET state='done',text=?,chars=?,ocr=?,error=NULL WHERE job=? AND seq=?",
                                           (text, len(text), int(used_ocr), key, seq))
                        except p.FileError as error:
                            if 'MẬT' in str(error):
                                self.fail(key, 'blocked', 'Tài liệu có dấu MẬT bị chặn; không trả chữ hoặc tệp.')
                                return self.status(key)
                            # Only vetted error messages; never native stderr or file content.
                            with self.connect() as db:
                                db.execute("UPDATE units SET state='failed',error=? WHERE job=? AND seq=?", (str(error), key, seq))
                        if after_unit:
                            after_unit(seq + 1)
                status = self.status(key)
                self.fail(key, 'done' if status['total'] and status['completed'] == status['total'] else 'partial',
                          None if status['total'] and status['completed'] == status['total'] else 'Còn phần chưa đọc; dùng Thử lại phần lỗi.')
            except p.FileError as error:
                self.fail(key, 'blocked' if 'MẬT' in str(error) else 'failed', str(error))
            return self.status(key)

    def fail(self, key, state, error):
        with self.connect() as db:
            db.execute('UPDATE jobs SET state=?,error=?,updated=? WHERE id=?', (state, error, time.time(), key))
            if state == 'blocked':
                db.execute("UPDATE units SET text='',chars=0,state='failed',error='Tài liệu bị chặn' WHERE job=?", (key,))

    def result(self, key):
        status = self.status(key)
        if status['state'] != 'done':
            return {'ok': False, 'processingState': 'error', 'error': status['error'] or 'Tệp chưa đọc đầy đủ.', 'job': status}
        with self.connect() as db:
            rows = db.execute('SELECT label,text FROM units WHERE job=? ORDER BY seq', (key,)).fetchall()
        text = '\n\n'.join(f"## {r['label']}\n{r['text']}" for r in rows)
        data = (self.folder(key) / 'source').read_bytes()
        # Tệp trên 10 MiB chỉ trả chữ đã đọc, không kèm bản gốc (tin đẩy sang FINE giới hạn 15 MB).
        original = {'contentBase64': base64.b64encode(data).decode('ascii')} if len(data) <= p.MAX_FILE else {'originalOmitted': True}
        out = {'ok': True, 'fileName': status['fileName'], 'mimeType': p.MIME[p.safe_name(status['fileName'])],
               **original, 'sizeBytes': len(data), 'extractedText': text,
               'processingState': 'done', 'job': status}
        if p.safe_name(status['fileName']) == 'zip':
            # Danh sách tệp trong ZIP để FINE hỏi "Giải nén / Giải nén và Lưu" trước khi xử lý tiếp.
            chars, skipped = {}, {}
            for r in rows:
                member = r['label'].split(' · ', 1)[0]
                if (r['text'] or '').startswith('[Tệp này chưa đọc được: '):
                    skipped[member] = (r['text'] or '')[24:-1]
                    continue
                chars[member] = chars.get(member, 0) + len(r['text'] or '')
            members = [{'name': name, 'size': len(content), 'chars': chars.get(name, 0),
                        **({'skipped': True, 'reason': skipped[name]} if name in skipped and not chars.get(name) else {})}
                       for name, content in p.checked_zip(data)]
            out.update(archive=True, memberCount=len(members), members=members)
        return out

    def export(self, key, format):
        if format not in ('md', 'docx', 'pdf'):
            raise p.FileError('Chỉ xuất Markdown, DOCX hoặc PDF.')
        folder = self.folder(key)
        with (folder / 'lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise p.FileError('Tác vụ đang đọc; chưa xuất tệp.') from None
            if self.status(key)['state'] != 'done':
                raise p.FileError('Chưa đọc đầy đủ hoặc tệp bị chặn; chưa xuất sản phẩm.')
            target = folder / f'result.{format}'
            if not target.exists():
                with self.connect() as db:
                    rows = db.execute('SELECT label,text FROM units WHERE job=? ORDER BY seq', (key,)).fetchall()
                with tempfile.TemporaryDirectory(prefix='fine-export-') as tmp:
                    work = Path(tmp)
                    if format == 'md':
                        content = '\n\n'.join(f"## {r['label']}\n\n{r['text']}" for r in rows).encode('utf-8')
                    else:
                        from docx import Document
                        from docx.shared import Pt
                        doc = Document(); doc.styles['Normal'].font.name = 'DejaVu Sans'; doc.styles['Normal'].font.size = Pt(11)
                        for row in rows:
                            doc.add_heading(row['label'], level=2)
                            for line in row['text'].splitlines(): doc.add_paragraph(line)
                        source = work / 'result.docx'; doc.save(source)
                        if format == 'pdf':
                            if os.environ.get('FINE_FILE_SANDBOX') != '1':
                                raise p.FileError('Xuất PDF phải chạy trong vùng cục bộ không có mạng.')
                            p.command(['libreoffice', '-env:UserInstallation=file://' + str(work / 'profile'), '--headless', '--convert-to', 'pdf', '--outdir', str(work), str(source)], work, time.monotonic() + 60)
                        output = work / f'result.{format}'
                        if not output.exists() or output.stat().st_size > p.MAX_FILE:
                            raise p.FileError('Không dựng được tệp kết quả hoặc vượt 10 MiB.')
                        content = output.read_bytes()
                    if len(content) > p.MAX_FILE:
                        raise p.FileError('Tệp kết quả vượt 10 MiB.')
                    temporary = folder / 'result.tmp'
                    with temporary.open('wb') as out:
                        os.chmod(temporary, 0o600); out.write(content); out.flush(); os.fsync(out.fileno())
                    temporary.replace(target)
            content = target.read_bytes()
        return {'fileName': f'ket-qua.{format}', 'checksum': hashlib.sha256(content).hexdigest(),
                'contentBase64': base64.b64encode(content).decode('ascii')}

    def prune(self, now=None):
        import shutil
        cutoff = (now if now is not None else time.time()) - RETENTION_SECONDS
        with self.connect() as db:
            expired = [r[0] for r in db.execute('SELECT id FROM jobs WHERE created<?', (cutoff,))]
        for key in expired:
            folder = self.folder(key)
            if not folder.exists():
                continue
            with (folder / 'lock').open('a') as lock:
                try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError: continue
                with self.connect() as db:
                    db.execute('DELETE FROM units WHERE job=?', (key,))
                    db.execute('DELETE FROM jobs WHERE id=?', (key,))
                shutil.rmtree(folder)


if __name__ == '__main__':
    os.umask(0o077)
    try:
        jobs = Jobs(os.environ['FINE_FILE_JOB_DIR'])
        if len(sys.argv) > 3 and sys.argv[2] == 'export':
            print(json.dumps(jobs.export(sys.argv[1], sys.argv[3])))
        else:
            jobs.run(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else 'continue')
    except Exception:
        # No output: this worker never logs private data or native diagnostics.
        sys.exit(1)
