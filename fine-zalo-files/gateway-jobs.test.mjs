import { describe, it, expect, vi } from 'vitest';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { bindNativeJob, installNativeJobs, nativeKey, receiveNativeAttachment, resumeNativeJob } from './gateway-jobs.mjs';

async function setup() {
  const stateDir = await mkdtemp(join(tmpdir(), 'fine-native-api-'));
  const handlers = new Map();
  const api = { get: (p, f) => handlers.set('GET '+p, f), post: (p, f) => handlers.set('POST '+p, f) };
  const processor = vi.fn(async (_key, action) => ({ ok: true, job: { state: action === 'upload' ? 'pending' : 'done' } }));
  installNativeJobs(api, { stateDir, wrap: f => f, ownerOf: r => r.body?.owner, connFor: () => ({ id: 'c', owner: 'owner' }), processor });
  const response = { status: vi.fn().mockReturnThis(), json: vi.fn() };
  return { stateDir, handlers, processor, response, clean: () => rm(stateDir, { recursive: true, force: true }) };
}
describe('Current gateway native job adapter', () => {
  it('rejects missing or mismatched owner before contacting processor', async () => {
    const s = await setup();
    try {
      const handler = s.handlers.get('GET /connections/:id/file-jobs');
      await expect(handler({ body: {} }, s.response)).rejects.toThrow('Cần tài khoản chủ');
      await expect(handler({ body: { owner: 'other' } }, s.response)).rejects.toThrow('Không tìm thấy');
      expect(s.processor).not.toHaveBeenCalled();
    } finally { await s.clean(); }
  });
  it('upload duplicates bind one source and reuse exactly the same native key', async () => {
    const s = await setup();
    try {
      const request = { body: { owner: 'owner', jobId: '11111111-1111-4111-a111-111111111111', threadId: '123', fileName: 'mau.docx', contentBase64: 'YWJj' } };
      const handler = s.handlers.get('POST /connections/:id/file-jobs/upload');
      await handler(request, s.response); await handler(request, s.response);
      expect(s.processor.mock.calls[0][0]).toBe(s.processor.mock.calls[1][0]);
      await expect(bindNativeJob(s.stateDir, { key: nativeKey('owner','c',request.body.jobId), owner: 'other', connectionId: 'c', threadId: '123', fileName: 'mau.docx' })).rejects.toThrow('nguồn khác');
    } finally { await s.clean(); }
  });
  it('restart requires confirmation and status cannot traverse paths', async () => {
    const s = await setup();
    try {
      const key = nativeKey('owner','c','id');
      await bindNativeJob(s.stateDir, { key, owner: 'owner', connectionId: 'c', threadId: '123', fileName: 'mau.pdf' });
      const handler = s.handlers.get('POST /connections/:id/file-jobs/:key/:action');
      await expect(handler({ body: { owner: 'owner' }, params: { key, action: 'restart' } }, s.response)).rejects.toThrow('xác nhận');
      await expect(handler({ body: { owner: 'owner' }, params: { key: '../../private', action: 'status' } }, s.response)).rejects.toThrow('Mã tác vụ');
      expect(s.processor).not.toHaveBeenCalled();
      await handler({ body: { owner: 'owner' }, params: { key, action: 'continue' } }, s.response);
      expect(s.processor).toHaveBeenCalledWith(key, 'continue', {});
    } finally { await s.clean(); }
  });
  it('Zalo Excel attachments stay on the filtered legacy reader (v1.8.6)', async () => {
    const s = await setup();
    try {
      const event = { owner: 'owner', connectionId: 'c', threadId: '123' };
      for (const fileName of ['VTVL.xlsx', 'bang.XLSX', 'anh.png', 'cu.xls', 'so.csv'])
        expect(await receiveNativeAttachment(s.stateDir, event, 'a'.repeat(64), { fileName }, s.processor)).toBeNull();
      expect(s.processor).not.toHaveBeenCalled();
    } finally { await s.clean(); }
  });
  it('falls back to the legacy reader when the native job store is unavailable', async () => {
    const s = await setup();
    try {
      const processor = vi.fn(async () => { throw Object.assign(new Error('Thư mục tiến độ /jobs chưa ghi được'), { status: 503 }); });
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      const event = { owner: 'owner', connectionId: 'c', threadId: '123' };
      expect(await receiveNativeAttachment(s.stateDir, event, 'b'.repeat(64), { fileName: 'MẪU ĐĂNG KÝ.doc', contentBase64: 'QUJD' }, processor)).toBeNull();
      expect(processor).toHaveBeenCalledTimes(1);
      warn.mockRestore();
    } finally { await s.clean(); }
  });
});
describe('v1.13.0 long documents', () => {
  it('continues a paused job automatically instead of failing the attachment', async () => {
    const stateDir = await mkdtemp(join(tmpdir(), 'fine-native-paused-'));
    try {
      const states = ['paused', 'paused', 'done'];
      const processor = vi.fn(async (_key, action) => {
        if (action === 'upload') return { ok: true, job: { state: 'pending' } };
        if (action === 'continue') return { ok: true, started: true };
        if (action === 'result') return { ok: true, fileName: 'Luat.pdf', extractedText: 'Điều 1', processingState: 'done' };
        return { ok: true, job: { state: states.shift() } };
      });
      const event = { owner: 'o', connectionId: 'c', threadId: '1', msgId: 'm' };
      const result = await receiveNativeAttachment(stateDir, event, 'c'.repeat(64), { fileName: 'Luat.pdf', contentBase64: 'QUJD' }, processor);
      expect(result.processingState).toBe('done');
      expect(processor.mock.calls.filter(c => c[1] === 'continue')).toHaveLength(2);
    } finally { await rm(stateDir, { recursive: true, force: true }); }
  }, 15000);
});
describe('v1.16.2 resume after FINE re-sends the same message', () => {
  const key = 'b'.repeat(64);
  it('continues a partial job from its saved progress and returns the result', async () => {
    let state = 'partial';
    const processor = vi.fn(async (_k, action) => {
      if (action === 'continue') state = 'done';
      return action === 'result' ? { ok: true, processingState: 'done', extractedText: 'xong' } : { ok: true, job: { state } };
    });
    const result = await resumeNativeJob(key, processor);
    expect(result.extractedText).toBe('xong');
    expect(processor.mock.calls.map(c => c[1])).toEqual(['status', 'continue', 'status', 'result']);
    expect(processor.mock.calls.some(c => c[1] === 'upload')).toBe(false);
  });
  it('returns a finished job without continuing it', async () => {
    const processor = vi.fn(async (_k, action) => action === 'result' ? { ok: true, extractedText: 'a' } : { ok: true, job: { state: 'done' } });
    expect((await resumeNativeJob(key, processor)).extractedText).toBe('a');
    expect(processor.mock.calls.map(c => c[1])).toEqual(['status', 'result']);
  });
  it('gives null when there is no job, or the job failed, so the caller keeps its old error', async () => {
    expect(await resumeNativeJob(key, vi.fn(async () => { throw Object.assign(new Error('Không tìm thấy'), { status: 404 }); }))).toBeNull();
    expect(await resumeNativeJob(key, vi.fn(async () => ({ ok: true, job: { state: 'failed' } })))).toBeNull();
  });
});
