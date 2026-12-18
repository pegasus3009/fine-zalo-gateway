import { receiveNativeAttachment, resumeNativeJob } from './gateway-jobs.mjs';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, open, writeFile, readFile, rm, stat, readdir } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';

const processor = fileURLToPath(new URL('./processor.py', import.meta.url));
const MAX_OUTPUT = 45_000_000; // v1.13.0: tài liệu tới 30 MiB (base64 ~40 MB) đi qua bộ tải và bộ đọc
const SAFE_ERROR = 'Chưa xử lý được file; không tự thử lại.';

function run(binary, args, input, timeout) {
  return new Promise((resolve, reject) => {
    const child = spawn(binary, args, { stdio: ['pipe', 'pipe', 'ignore'] });
    const chunks = []; let size = 0, failure = null;
    const timer = setTimeout(() => { failure = new Error('Xử lý file quá thời gian; không tự thử lại.'); child.kill('SIGKILL'); }, timeout);
    child.stdout.on('data', chunk => { size += chunk.length; if (size > MAX_OUTPUT) { failure = new Error('Kết quả file vượt 45 MB.'); child.kill('SIGKILL'); } else chunks.push(chunk); });
    child.stdin.on('error', () => {});
    child.on('error', () => { clearTimeout(timer); reject(new Error('Bộ xử lý cục bộ chưa sẵn sàng.')); });
    child.on('close', () => {
      clearTimeout(timer);
      if (failure) { reject(failure); return; }
      try {
        const data = JSON.parse(Buffer.concat(chunks).toString('utf8'));
        if (data.ok !== true) { reject(new Error(data.error || SAFE_ERROR)); return; }
        resolve(data);
      } catch { reject(new Error(SAFE_ERROR)); }
    });
    child.stdin.end(JSON.stringify(input));
  });
}

/** Call only after the real gateway has authorized the selected nick/chat/owner. No Zalo or FINE network send here. */
export async function receiveZaloFile(event, file, { stateDir, onState = async () => {}, image = 'fine-zalo-files:1' }) {
  if (![event.owner, event.connectionId, event.msgId, event.threadId, file.fileName].every(value => typeof value === 'string' && value.length > 0 && value.length <= 180)) throw new Error('Thiếu định danh file hoặc hội thoại.');
  if (typeof stateDir !== 'string' || !stateDir || image !== 'fine-zalo-files:1') throw new Error('Chưa cấu hình thư mục riêng hoặc bộ xử lý cố định.');
  const key = createHash('sha256').update(JSON.stringify([event.owner, event.connectionId, event.msgId, file.key ?? file.fileName])).digest('hex');
  await mkdir(stateDir, { recursive: true, mode: 0o700 });
  const path = join(stateDir, `${key}.json`);
  let claim;
  try { claim = await open(path, 'wx', 0o600); }
  catch (error) {
    if (error.code !== 'EEXIST') throw new Error('Chưa khóa được file; không xử lý.');
    const until = Date.now() + 165000;
    let stale = false;
    for (;;) {
      try {
        const saved = JSON.parse(await readFile(`${path}.result`, 'utf8'));
        if (Date.now() - saved.at < 3600000) return { duplicate: true, key, attachment: saved.attachment };
        await rm(`${path}.result`, { force: true }); break;
      } catch { /* a concurrent claimant may still be writing its result */ }
      let prior = null; try { prior = JSON.parse(await readFile(path, 'utf8')); } catch { /* claim exists before its first durable JSON write */ }
      if (prior?.delivered) return { duplicate: true, key };
      const age = Date.now() - (await stat(path)).mtimeMs;
      if (age >= 165000) { stale = true; break; }
      if (Date.now() >= until) break;
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    // v1.16.2: a stale claim after FINE's timeout may still have a native job with saved progress: continue it, never re-download.
    const resumed = stale ? await resumeNativeJob(key).catch(() => null) : null;
    if (resumed) {
      const { ok: _resumedOk, ...attachment } = resumed;
      await writeFile(`${path}.result`, JSON.stringify({ at: Date.now(), attachment }), { mode: 0o600 });
      return { duplicate: false, key, attachment };
    }
    return { duplicate: true, key, attachment: { fileName: file.fileName, processingState: 'error', processingError: 'Tác vụ file bị ngắt hoặc kết quả tạm đã hết hạn; không tự chạy lại.' } };
  }
  await claim.writeFile(JSON.stringify({ state: 'received', at: new Date().toISOString() }));
  await claim.sync(); await claim.close();
  const state = async value => {
    // Content-free durable status. Never retain URL, file bytes, OCR text, cookies or API keys here.
    await writeFile(path, JSON.stringify({ state: value, at: new Date().toISOString() }), { mode: 0o600 });
    await onState({ key, state: value });
  };
  let downloadedName = '';
  try {
    await onState({ key, state: 'received' });
    const downloaded = file.contentBase64
      ? { fileName: file.fileName, contentBase64: file.contentBase64 }
      : file.driveUrl
        // v1.13.0: link Google Drive/Docs công khai, tải qua danh sách máy chủ Google cố định.
        ? await run('python3', [processor, 'drive'], { url: file.driveUrl }, 100000)
        : await run('python3', [processor, 'download'], { fileName: file.fileName, url: file.downloadUrl || file.fileUrl || file.url || file.href }, 100000);
    downloadedName = typeof downloaded.fileName === 'string' ? downloaded.fileName : '';
    await state('processing');
    const native = await receiveNativeAttachment(stateDir, event, key, downloaded);
    if (native) {
      const { ok: _nativeOk, ...attachment } = native;
      await writeFile(`${path}.result`, JSON.stringify({ at: Date.now(), attachment }), { mode: 0o600 });
      await state('done');
      return { duplicate: false, key, attachment };
    }
    const body = JSON.stringify(downloaded);
    if (Buffer.byteLength(body) > MAX_OUTPUT) throw new Error('Yêu cầu xử lý file vượt 45 MB.');
    const response = await fetch('http://zalo-file-processor:8091/process', { method: 'POST', headers: { 'content-type': 'application/json', 'x-file-job': key }, body, signal: AbortSignal.timeout(125000), redirect: 'error' });
    if (!response.ok) throw new Error(response.status === 429 ? 'Bộ xử lý file đang bận; tác vụ chưa được thực hiện.' : 'Bộ xử lý file cục bộ không phản hồi hợp lệ.');
    const reader = response.body?.getReader();
    if (!reader) throw new Error(SAFE_ERROR);
    let size = 0; const chunks = [];
    try { for (;;) { const part = await reader.read(); if (part.done) break; size += part.value.length; if (size > MAX_OUTPUT) throw new Error('Kết quả file vượt 45 MB.'); chunks.push(part.value); } }
    finally { await reader.cancel().catch(() => {}); }
    const result = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (result.ok !== true) throw new Error(result.error || SAFE_ERROR);
    // The caller sends this final attachment using its existing signed webhook publisher.
    // No interim webhook: the current FINE Bot queue is at-most-once per message.
    const { ok: _ok, ...attachment } = result;
    await writeFile(`${path}.result`, JSON.stringify({ at: Date.now(), attachment }), { mode: 0o600 });
    await state('done');
    return { duplicate: false, key, attachment };
  } catch (error) {
    await state('error');
    const attachment = { fileName: downloadedName || file.fileName, processingState: 'error', processingError: error instanceof Error ? error.message : SAFE_ERROR };
    await writeFile(`${path}.result`, JSON.stringify({ at: Date.now(), attachment }), { mode: 0o600 });
    return { duplicate: false, key, attachment };
  }
}

export async function acknowledgeZaloFile(stateDir, key) {
  if (!/^[a-f0-9]{64}$/.test(key)) throw new Error('Mã file không hợp lệ.');
  const path = join(stateDir, `${key}.json`);
  const prior = JSON.parse(await readFile(path, 'utf8'));
  await writeFile(path, JSON.stringify({ state: prior.state, delivered: true, at: new Date().toISOString() }), { mode: 0o600 });
  await rm(`${path}.result`, { force: true });
}

export async function pruneZaloFileCache(stateDir, now = Date.now()) {
  let files; try { files = await readdir(stateDir); } catch (error) { if (error.code === 'ENOENT') return; throw error; }
  for (const name of files) {
    if (!/^[a-f0-9]{64}\.json\.result$/.test(name)) continue;
    const path = join(stateDir, name);
    try { if (now - (await stat(path)).mtimeMs >= 3600000) await rm(path, { force: true }); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
  }
}