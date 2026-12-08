import path from 'node:path';

import { receiveZaloFile, acknowledgeZaloFile } from '../fine-zalo-files/gateway-files.mjs';

// v1.10.0: mọi tệp đọc được hoặc nhận diện được đều đi qua bộ đọc; tệp chưa đọc được nhận lời nói thật, không bị bỏ.
const TYPES = /\.(docx?|xlsx?|pptx?|csv|tsv|pdf|png|jpe?g|webp|gif|bmp|tiff?|zip|rar|7z|gz|tar|txt|md|json|log|ya?ml|xml|html?|rtf|od[tsp]|mp3|m4a|aac|ogg|oga|opus|wav|amr|flac|mp4|mov|3gp|webm|mkv|avi)$/i;
const EXT_BY_MIME = {
  'application/pdf': 'pdf',
  'application/msword': 'doc',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
  'application/zip': 'zip',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'xlsx',
  'application/vnd.ms-excel': 'xls',
  'text/csv': 'csv',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'pptx',
  'application/vnd.ms-powerpoint': 'ppt',
  'text/plain': 'txt',
  'text/markdown': 'md',
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/webp': 'webp',
  'image/gif': 'gif',
  'application/json': 'json',
  'text/html': 'html',
  'application/rtf': 'rtf',
  'audio/mpeg': 'mp3',
  'audio/mp4': 'm4a',
  'audio/ogg': 'ogg',
  'audio/amr': 'amr',
  'video/mp4': 'mp4',
};

function cleanName(value) {
  if (typeof value !== 'string') return '';
  return value.trim().replace(/[\\/:\x00-\x1f]/g, '_').slice(0, 180);
}

function urlName(url) {
  try {
    const pathname = new URL(url).pathname;
    return decodeURIComponent(pathname.split('/').pop() || '');
  } catch {
    return '';
  }
}

function extensionFor(file, message, url) {
  const mime = String(file.mimeType || file.mime || message.mimeType || message.mime || '').toLowerCase();
  if (EXT_BY_MIME[mime]) return EXT_BY_MIME[mime];
  const candidate = urlName(url);
  const found = candidate.match(/\.([a-z0-9]{1,8})$/i);
  if (found) return found[1].toLowerCase();
  const type = String(file.type || message.type || '').toLowerCase();
  if (/pdf/.test(type)) return 'pdf';
  if (/docx/.test(type)) return 'docx';
  if (/doc/.test(type)) return 'doc';
  if (/zip/.test(type)) return 'zip';
  if (/png/.test(type)) return 'png';
  if (/jpe?g|photo/.test(type)) return 'jpg';
  if (/webp/.test(type)) return 'webp';
  if (/markdown|md/.test(type)) return 'md';
  if (/text|txt/.test(type)) return 'txt';
  return '';
}

function attachmentName(file, message, url) {
  const candidates = [
    file.fileName, file.filename, file.name, file.description,
    message.fileName, message.filename, message.name,
    urlName(url),
  ];
  for (const candidate of candidates) {
    const name = cleanName(candidate);
    if (name) return name;
  }
  const ext = extensionFor(file, message, url);
  return ext ? `tep-zalo.${ext}` : '';
}

/** javis-zalo v1.14.0 emits {attachment:{url,description,type},id,threadType:'dm'|'group'}. */
export function gatewayFile(message) {
  const file = message.attachment;
  if (!file || typeof file !== 'object') return null;
  const url = file.url || file.href || file.downloadUrl || '';
  const name = attachmentName(file, message, url);
  const kind = String(file.type || message.type || file.mimeType || message.mimeType || '');
  if (name && (TYPES.test(name) || /file|document|attachment|voice|audio|video/i.test(kind))) {
    return { fileName: name, url, ...(file.contentBase64 ? { contentBase64: file.contentBase64 } : {}) };
  }
  if (/photo|image/i.test(kind) && (url || file.contentBase64)) {
    const ext = extensionFor(file, message, url) || 'jpg';
    return { fileName: `anh-zalo.${ext}`, ...(url ? { url } : {}), ...(file.contentBase64 ? { contentBase64: file.contentBase64 } : {}) };
  }
  return null;
}

const IMAGE_NAME = /\.(png|jpe?g|webp|gif|bmp|tiff?)$/i;

/**
 * v1.14.0: a reply that quotes an earlier FILE (any text, even ".") re-reads that file from the quote's link, so a
 * file that failed before (old limits, busy reader) is read again. v1.15.0: quoted photos are re-downloaded too.
 * Returns null when the quote has no file link; an expired link comes back as a normal file error.
 */
export function quotedGatewayFile(message) {
  const q = message?.replyTo;
  const att = q && typeof q === 'object' ? q.attachment : null;
  if (!att || typeof att !== 'object' || !att.url || message.attachment) return null;
  const quotedMsgId = q.msgId ? String(q.msgId) : null;
  // v1.15.0: a quoted photo (incl. one the bot itself sent) is re-downloaded so FINE can look at it again.
  const photoType = /photo|image|^32$/i.test(String(att.type ?? ''));
  if (photoType || IMAGE_NAME.test(urlName(att.url))) {
    const ext = (urlName(att.url).match(/\.(png|jpe?g|webp|gif)$/i)?.[1] || 'jpg').toLowerCase();
    return { fileName: `anh-trich-dan.${ext === 'jpeg' ? 'jpg' : ext}`, url: att.url, quoted: true, quotedMsgId, imageCaption: att.description ?? null };
  }
  const file = gatewayFile({ attachment: { url: att.url, description: att.description, type: 'share.file' } });
  if (!file || IMAGE_NAME.test(file.fileName) || !TYPES.test(file.fileName)) return null;
  return { ...file, quoted: true, quotedMsgId };
}

export async function prepareGatewayMessage(connection, message, dataDir, onState, receiver = receiveZaloFile) {
  const base = { ...message, msgId: String(message.msgId || message.id || message.cliMsgId || ''), threadType: message.threadType === 'dm' ? 0 : message.threadType === 'group' ? 1 : message.threadType };
  // The quoted file's signed link never travels to FINE; only its name and type.
  if (base.replyTo?.attachment) base.replyTo = { ...base.replyTo, attachment: { type: base.replyTo.attachment.type ?? null, description: base.replyTo.attachment.description ?? null } };
  const quoted = gatewayFile(message) ? null : quotedGatewayFile(message);
  if (quoted) {
    const { quoted: _q, quotedMsgId, imageCaption, ...file } = quoted;
    const result = await receiver({ owner: connection.owner, connectionId: connection.id, msgId: base.msgId, threadId: String(message.threadId || '') }, { ...file, key: `quote:${quotedMsgId || file.fileName}` }, { stateDir: path.join(dataDir, 'file-journal'), onState });
    // An already-delivered quote is published without the file, never dropped: the reply text still matters.
    if (!result.attachment) return { message: base, keys: [] };
    base.attachments = [{ mimeType: 'application/octet-stream', ...result.attachment, quoted: true, quotedMsgId, ...(imageCaption ? { quotedCaption: imageCaption } : {}) }];
    if (Buffer.byteLength(JSON.stringify(base)) > 14900000) base.attachments = [{ fileName: file.fileName, mimeType: 'application/octet-stream', processingState: 'error', processingError: 'File và văn bản vượt giới hạn webhook 15 MB; hãy chia nhỏ file.', quoted: true, quotedMsgId }];
    return { message: base, keys: result.key ? [result.key] : [] };
  }
  const file = gatewayFile(message);
  if (!file) return { message: base, keys: [] };
  const result = await receiver({ owner: connection.owner, connectionId: connection.id, msgId: base.msgId, threadId: String(message.threadId || '') }, file, { stateDir: path.join(dataDir, 'file-journal'), onState });
  if (!result.attachment) return { message: null, keys: [] }; // already acknowledged, never replay the old file
  // Remove the signed CDN URL from publication; only processed file or safe error travels to FINE.
  delete base.attachment;
  base.attachments = [{ mimeType: 'application/octet-stream', ...result.attachment }];
  if (Buffer.byteLength(JSON.stringify(base)) > 14900000) base.attachments = [{ fileName: file.fileName, processingState: 'error', processingError: 'File và văn bản vượt giới hạn webhook 15 MB; hãy chia nhỏ file.' }];
  return { message: base, keys: result.key ? [result.key] : [] };
}

export async function acknowledgeGatewayFiles(dataDir, keys) {
  for (const key of keys) await acknowledgeZaloFile(path.join(dataDir, 'file-journal'), key);
}