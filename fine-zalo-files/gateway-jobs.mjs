// Installed beside the CURRENT gateway. No login, cookie or Zalo transport changes.
import { createHash } from 'node:crypto';
import { mkdir, open, readFile, readdir } from 'node:fs/promises';
import { join } from 'node:path';

const keyPattern = /^[a-f0-9]{64}$/;
const actions = new Set(['status', 'continue', 'retry_failed', 'restart', 'result', 'export']);
const fail = (message, status = 400) => Object.assign(new Error(message), { status });
export const nativeKey = (owner, connection, id) => createHash('sha256').update(JSON.stringify([owner, connection, id])).digest('hex');
export async function bindNativeJob(dir, binding) {
  if (!keyPattern.test(binding.key) || !binding.owner || !binding.connectionId || !binding.threadId) throw fail('Thiếu quyền sở hữu tác vụ.');
  await mkdir(join(dir, 'native-bindings'), { recursive: true, mode: 0o700 });
  const path = join(dir, 'native-bindings', binding.key + '.json');
  try {
    const file = await open(path, 'wx', 0o600);
    try { await file.writeFile(JSON.stringify(binding)); await file.sync(); } finally { await file.close(); }
  } catch (error) {
    if (error.code !== 'EEXIST') throw error;
    const prior = JSON.parse(await readFile(path, 'utf8'));
    for (const field of ['owner', 'connectionId', 'threadId', 'fileName']) if (prior[field] !== binding[field]) throw fail('Mã tệp đã gắn với nguồn khác.', 409);
  }
}
async function readBinding(dir, key, owner, connection) {
  if (!keyPattern.test(key)) throw fail('Mã tác vụ không hợp lệ.');
  let binding; try { binding = JSON.parse(await readFile(join(dir, 'native-bindings', key + '.json'), 'utf8')); } catch { throw fail('Không tìm thấy tác vụ tệp.', 404); }
  if (binding.owner !== owner || binding.connectionId !== connection) throw fail('Không tìm thấy tác vụ tệp.', 404);
  return binding;
}
export async function nativeProcessor(key, action, body = {}) {
  if (!keyPattern.test(key) || ![...actions, 'upload'].includes(action)) throw fail('Thao tác tệp không hợp lệ.');
  const response = await fetch(`http://zalo-file-processor:8091/jobs/${action}`, {
    method: 'POST', headers: { 'content-type': 'application/json', 'x-file-job': key },
    body: JSON.stringify(body), redirect: 'error', signal: AbortSignal.timeout(action === 'export' ? 70000 : action === 'upload' ? 60000 : 15000),
  });
  const reader = response.body?.getReader(); if (!reader) throw fail('Bộ đọc chưa phản hồi.', 502);
  const chunks = []; let length = 0;
  try { for (;;) { const part = await reader.read(); if (part.done) break; length += part.value.length; if (length > 45000000) throw fail('Kết quả vượt giới hạn truyền.', 413); chunks.push(part.value); } }
  finally { await reader.cancel().catch(() => {}); }
  let data; try { data = JSON.parse(Buffer.concat(chunks).toString('utf8')); } catch { throw fail('Bộ đọc chưa phản hồi hợp lệ.', 502); }
  if (!response.ok || data.ok === false) throw fail(data.error || 'Bộ đọc chưa hoàn tất.', response.ok ? 409 : response.status);
  return data;
}
/** Existing CDN downloader supplies bytes once; non-native formats keep the old reader. */
export async function receiveNativeAttachment(stateDir, event, key, downloaded, processor = nativeProcessor) {
  // Excel stays on processor.py (v1.8.6 text filter): fast, no resumable job needed.
  if (!/\.(doc|docx|pdf|pptx|zip|txt|md)$/i.test(downloaded.fileName || '')) return null;
  await bindNativeJob(stateDir, { key, owner: event.owner, connectionId: event.connectionId, threadId: event.threadId, fileName: downloaded.fileName });
  try { await processor(key, 'upload', downloaded); }
  catch (error) {
    // Bộ đọc bền vững chưa sẵn sàng (volume /jobs, cấu hình): đọc bằng bộ đọc cũ thay vì báo lỗi tệp.
    console.warn('native file job unavailable, using legacy reader', error?.status || '');
    return null;
  }
  return pollNativeJob(key, processor);
}
/** Wait up to 120 s for a native job, continuing a paused one up to 3 times. */
async function pollNativeJob(key, processor) {
  const until = Date.now() + 120000;
  let resumed = 0;
  while (Date.now() < until) {
    const response = await processor(key, 'status');
    if (response.job?.state === 'done') return processor(key, 'result');
    // v1.13.0: hết lượt 120 giây giữa chừng (PDF dài, nhiều trang scan) thì đọc tiếp ngay, không bắt chủ bấm Tiếp tục.
    if (response.job?.state === 'paused' && resumed < 3) { resumed += 1; await processor(key, 'continue').catch(() => {}); await new Promise(resolve => setTimeout(resolve, 1500)); continue; }
    if (['partial', 'paused', 'failed', 'blocked'].includes(response.job?.state)) throw fail(response.job.error || 'Còn phần chưa đọc; mở Tiến độ tệp để tiếp tục.');
    await new Promise(resolve => setTimeout(resolve, 1500));
  }
  throw fail('Đã lưu tiến độ; mở Tiến độ tệp để tiếp tục, không tải lại tệp.');
}
/**
 * v1.16.2: FINE re-sends the same message after its 200 s timeout. If the earlier run left a native job
 * (same key), pick it up from its saved progress instead of failing; null = no job to resume.
 */
export async function resumeNativeJob(key, processor = nativeProcessor) {
  let state;
  try { state = (await processor(key, 'status'))?.job?.state; } catch { return null; }
  if (!state || ['failed', 'blocked'].includes(state)) return null;
  if (state === 'done') return processor(key, 'result');
  if (state === 'partial') await processor(key, 'continue').catch(() => {});
  return pollNativeJob(key, processor);
}
// API router already checks the gateway secret. This layer additionally REQUIRES owner.
export function installNativeJobs(api, { connFor, ownerOf, wrap, stateDir, processor = nativeProcessor }) {
  const owned = req => { const owner = ownerOf(req); if (!owner) throw fail('Cần tài khoản chủ.', 401); const c = connFor(req); if (c.owner !== owner) throw fail('Không tìm thấy kết nối.', 404); return c; };
  api.get('/connections/:id/file-jobs', wrap(async (req, res) => {
    const c = owned(req); let names = [];
    try { names = await readdir(join(stateDir, 'native-bindings')); } catch (error) { if (error.code !== 'ENOENT') throw error; }
    const jobs = [];
    for (const name of names.filter(x => /^[a-f0-9]{64}\.json$/.test(x)).slice(-200)) {
      let binding; try { binding = await readBinding(stateDir, name.slice(0, 64), c.owner, c.id); } catch { continue; }
      try { const data = await processor(binding.key, 'status'); jobs.push({ ...binding, job: data.job }); } catch { /* expired originals are not advertised as available */ }
      if (jobs.length === 30) break;
    }
    res.json({ jobs });
  }));
  api.post('/connections/:id/file-jobs/upload', wrap(async (req, res) => {
    const c = owned(req), b = req.body;
    if (!/^[a-f0-9-]{36}$/.test(b.jobId || '') || !/^\d{1,30}$/.test(b.threadId || '') || typeof b.fileName !== 'string' || !/\.(doc|docx|pdf|xlsx|pptx|zip|txt|md)$/i.test(b.fileName) || /[\\/\x00-\x1f]/.test(b.fileName)) throw fail('Tên tệp hoặc chủ nhận không hợp lệ.');
    if (typeof b.contentBase64 !== 'string' || b.contentBase64.length > 13981016 || !/^[A-Za-z0-9+/]+={0,2}$/.test(b.contentBase64)) throw fail('Tệp vượt 10 MiB hoặc không hợp lệ.', 413);
    const key = nativeKey(c.owner, c.id, b.jobId);
    await bindNativeJob(stateDir, { key, owner: c.owner, connectionId: c.id, threadId: b.threadId, fileName: b.fileName });
    res.status(202).json(await processor(key, 'upload', { fileName: b.fileName, contentBase64: b.contentBase64 }));
  }));
  api.post('/connections/:id/file-jobs/:key/:action', wrap(async (req, res) => {
    const c = owned(req), { key, action } = req.params;
    if (!actions.has(action)) throw fail('Thao tác tệp chưa hỗ trợ.');
    await readBinding(stateDir, key, c.owner, c.id);
    if (action === 'restart' && req.body?.confirmed !== true) throw fail('Đọc lại từ đầu cần xác nhận.', 409);
    if (action === 'export' && !['md', 'docx', 'pdf'].includes(req.body?.format)) throw fail('Định dạng xuất không hợp lệ.');
    res.json(await processor(key, action, action === 'export' ? { format: req.body.format } : {}));
  }));
}
