import { beforeEach, describe, expect, it, vi } from 'vitest';
import { mkdtemp, readFile, rm, utimes, writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const fixture = vi.hoisted(() => ({ calls: 0, failed: false }));
vi.mock('node:child_process', async () => {
  const { EventEmitter } = await import('node:events');
  const { PassThrough } = await import('node:stream');
  return { spawn(binary, args) {
    const child = new EventEmitter(); child.stdin = new PassThrough(); child.stdout = new PassThrough(); child.kill = () => child.emit('close');
    if (args[0] === 'rm') { queueMicrotask(() => child.emit('close')); return child; }
    fixture.calls++;
    const chunks = [];
    child.stdin.on('data', data => chunks.push(data));
    child.stdin.on('finish', () => {
      const input = JSON.parse(Buffer.concat(chunks));
      const result = fixture.failed ? { ok: false, error: 'ZIP không hợp lệ.' } : binary === 'python3' ? { ok: true, fileName: input.fileName, contentBase64: 'QUJD' } : { ok: true, fileName: input.fileName, processingState: 'done', extractedText: 'Chữ OCR tiếng Việt', contentBase64: input.contentBase64 };
      child.stdout.write(JSON.stringify(result)); child.emit('close');
    });
    return child;
  } };
});
import { receiveZaloFile, acknowledgeZaloFile, pruneZaloFileCache } from './gateway-files.mjs';
const event = { owner: 'owner-1', connectionId: 'nick-1', msgId: 'msg-1', threadId: 'thread-1' };

describe('local gateway file adapter', () => {
  beforeEach(() => { fixture.calls = 0; fixture.failed = false;
    vi.stubGlobal('fetch', async (url, request) => {
      const input = JSON.parse(request.body);
      // Native resumable reader (gateway-jobs.mjs): PDF/DOCX/ZIP/TXT go through /jobs/*.
      if (String(url).includes('/jobs/')) {
        const route = String(url).split('/').pop();
        if (route === 'upload') { fixture.calls++; fixture.name = input.fileName; fixture.bytes = input.contentBase64; return new Response(JSON.stringify({ ok: true, job: { state: 'pending' } })); }
        if (route === 'status') return new Response(JSON.stringify({ ok: true, job: fixture.failed ? { state: 'failed', error: 'ZIP không hợp lệ.' } : { state: 'done' } }));
        return new Response(JSON.stringify({ ok: true, fileName: fixture.name, processingState: 'done', extractedText: 'Chữ OCR tiếng Việt', contentBase64: fixture.bytes }));
      }
      fixture.calls++;
      return new Response(JSON.stringify(fixture.failed ? { ok: false, error: 'ZIP không hợp lệ.' } : { ok: true, fileName: input.fileName, processingState: 'done', extractedText: 'Chữ OCR tiếng Việt', contentBase64: input.contentBase64 }));
    });
  });
  it('runs received/processing/done and prevents duplicate work across invocations', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'fine-files-test-')); const states = [];
    try {
      const options = { stateDir: dir, onState: async status => { states.push(status); } };
      const file = { fileName: 'scan.pdf', downloadUrl: 'https://file.zadn.vn/a?sign=private' };
      const result = await receiveZaloFile(event, file, options);
      const duplicate = await receiveZaloFile(event, file, options);
      expect(states.map(s => s.state)).toEqual(['received', 'processing', 'done']);
      expect(result.attachment.extractedText).toBe('Chữ OCR tiếng Việt');
      expect(duplicate.duplicate).toBe(true); expect(duplicate.attachment.extractedText).toBe('Chữ OCR tiếng Việt'); expect(fixture.calls).toBe(2);
      const journal = await readFile(join(dir, `${states[0].key}.json`), 'utf8');
      expect(journal).not.toContain('private'); expect(journal).not.toContain('Chữ OCR');
      expect(JSON.parse(journal).state).toBe('done');
      await acknowledgeZaloFile(dir, states[0].key);
      expect((await receiveZaloFile(event, file, options)).attachment).toBeUndefined();
      await expect(readFile(join(dir, `${states[0].key}.json.result`))).rejects.toThrow();
    } finally { await rm(dir, { recursive: true, force: true }); }
  });
  it('keeps a processing error terminal without returning bytes or auto-retry', async () => {
    fixture.failed = true; const dir = await mkdtemp(join(tmpdir(), 'fine-files-test-')); const states = [];
    try {
      const options = { stateDir: dir, onState: async value => { states.push(value.state); } };
      const file = { fileName: 'a.zip', contentBase64: 'QUJD' };
      const result = await receiveZaloFile(event, file, options);
      expect(states).toEqual(['received', 'processing', 'error']);
      expect(result.attachment.processingState).toBe('error');
      expect(result.attachment.contentBase64).toBeUndefined();
      expect((await receiveZaloFile(event, file, options)).attachment.processingState).toBe('error');
    } finally { await rm(dir, { recursive: true, force: true }); }
  });
  it('keeps Excel on the filtered legacy /process reader', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'fine-files-test-'));
    try {
      const urls = []; const prior = globalThis.fetch;
      vi.stubGlobal('fetch', async (url, request) => { urls.push(String(url)); return prior(url, request); });
      const result = await receiveZaloFile(event, { fileName: 'VTVL.xlsx', contentBase64: 'QUJD' }, { stateDir: dir });
      expect(result.attachment.processingState).toBe('done');
      expect(urls).toEqual(['http://zalo-file-processor:8091/process']);
    } finally { await rm(dir, { recursive: true, force: true }); }
  });
  it('allows only one attachment claim during concurrency', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'fine-files-test-'));
    try {
      const outcomes = await Promise.all([1, 2].map(() => receiveZaloFile(event, { fileName: 'a.txt', contentBase64: 'QUJD' }, { stateDir: dir })));
      expect(outcomes.filter(r => r.duplicate)).toHaveLength(1); expect(fixture.calls).toBe(1);
    } finally { await rm(dir, { recursive: true, force: true }); }
  });
  it('removes unacknowledged bytes after one hour without removing the replay receipt', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'fine-files-test-'));
    try {
      const result = await receiveZaloFile(event, { fileName: 'a.txt', contentBase64: 'QUJD' }, { stateDir: dir });
      await pruneZaloFileCache(dir);
      expect(JSON.parse(await readFile(join(dir, `${result.key}.json.result`), 'utf8')).attachment.contentBase64).toBe('QUJD');
      await pruneZaloFileCache(dir, Date.now() + 3600001);
      await expect(readFile(join(dir, `${result.key}.json.result`))).rejects.toThrow();
      expect(JSON.parse(await readFile(join(dir, `${result.key}.json`), 'utf8')).state).toBe('done');
    } finally { await rm(dir, { recursive: true, force: true }); }
  });
  it('v1.16.2: a stale claim re-sent by FINE continues the saved native job instead of failing, never re-downloading', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'fine-files-test-'));
    try {
      const file = { fileName: 'dai.pdf', downloadUrl: 'https://file.zadn.vn/a' };
      const key = createHash('sha256').update(JSON.stringify([event.owner, event.connectionId, event.msgId, file.fileName])).digest('hex');
      const claim = join(dir, `${key}.json`);
      await writeFile(claim, JSON.stringify({ state: 'processing' }));
      const old = new Date(Date.now() - 300000); await utimes(claim, old, old);
      let state = 'partial'; const routes = [];
      vi.stubGlobal('fetch', async url => {
        const route = String(url).split('/').pop(); routes.push(route);
        if (route === 'continue') state = 'done';
        if (route === 'result') return new Response(JSON.stringify({ ok: true, fileName: 'dai.pdf', processingState: 'done', extractedText: 'Đọc tiếp xong' }));
        return new Response(JSON.stringify({ ok: true, job: { state } }));
      });
      const result = await receiveZaloFile(event, file, { stateDir: dir });
      expect(result.attachment.extractedText).toBe('Đọc tiếp xong');
      expect(routes).toEqual(['status', 'continue', 'status', 'result']);
      expect(fixture.calls).toBe(0);
      expect(JSON.parse(await readFile(`${claim}.result`, 'utf8')).attachment.extractedText).toBe('Đọc tiếp xong');
    } finally { await rm(dir, { recursive: true, force: true }); }
  });
  it('v1.16.2: a stale claim with no native job keeps the old terminal error', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'fine-files-test-'));
    try {
      const file = { fileName: 'mat.pdf', downloadUrl: 'https://file.zadn.vn/a' };
      const key = createHash('sha256').update(JSON.stringify([event.owner, event.connectionId, event.msgId, file.fileName])).digest('hex');
      const claim = join(dir, `${key}.json`);
      await writeFile(claim, JSON.stringify({ state: 'processing' }));
      const old = new Date(Date.now() - 300000); await utimes(claim, old, old);
      vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ ok: false, error: 'Không tìm thấy tác vụ tệp.' }), { status: 404 }));
      const result = await receiveZaloFile(event, file, { stateDir: dir });
      expect(result.duplicate).toBe(true);
      expect(result.attachment.processingError).toContain('bị ngắt');
      expect(fixture.calls).toBe(0);
    } finally { await rm(dir, { recursive: true, force: true }); }
  });
});