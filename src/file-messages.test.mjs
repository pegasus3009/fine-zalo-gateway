import { describe, expect, it } from 'vitest';
import { gatewayFile, prepareGatewayMessage } from './file-messages.mjs';

describe('javis-zalo gateway attachment integration', () => {
  it('reads the real v1.14.0 attachment.url/description payload', () => {
    expect(gatewayFile({ attachment: { type: 'share.file', url: 'https://file.zadn.vn/file', description: 'bao-cao.doc' } })).toEqual({ fileName: 'bao-cao.doc', url: 'https://file.zadn.vn/file' });
  });
  it('does not download ordinary link cards', () => { expect(gatewayFile({ attachment: { url: 'https://example.com', description: 'Tin tức hôm nay' } })).toBeNull(); });
  it('recognizes Zalo photo URLs without a descriptive filename', () => { expect(gatewayFile({ attachment: { type: 'chat.photo', url: 'https://file.zadn.vn/photo.png' } })?.fileName).toBe('photo.png'); });
  it('prepares final file message under its owner and removes signed source URLs', async () => {
    let input;
    const result = await prepareGatewayMessage({ id: 'nick', owner: 'owner' }, { id: 'message', threadId: 'thread', threadType: 'dm', attachment: { description: 'a.zip', url: 'https://file.zadn.vn/f?secret=private' } }, '/private/data', async () => {}, async (event) => {
      input = event; return { key: 'key', attachment: { fileName: 'a.zip', extractedText: '# a.txt\nNội dung ZIP', processingState: 'done' } };
    });
    expect(input).toEqual({ owner: 'owner', connectionId: 'nick', msgId: 'message', threadId: 'thread' });
    expect(result.message.threadType).toBe(0); expect(result.message.msgId).toBe('message');
    expect(JSON.stringify(result.message)).not.toContain('secret');
    expect(result.message.attachments[0].extractedText).toContain('Nội dung ZIP');
  });
  it('a previously delivered attachment is skipped rather than processed again', async () => {
    const result = await prepareGatewayMessage({ id: 'nick', owner: 'owner' }, { id: 'message', threadId: 'thread', threadType: 'group', attachment: { description: 'a.txt', url: 'https://file.zadn.vn/f' } }, '/private/data', async () => {}, async () => ({ duplicate: true }));
    expect(result.message).toBeNull();
  });
});
import { quotedGatewayFile } from './file-messages.mjs';
import { extractQuoteAttachment } from '../vendor/javis-zalo/src/mcp/message-normalize.js';

describe('v1.14.0 quoted files', () => {
  const quote = { ownerId: '1', cliMsgType: 46, globalMsgId: 8568659192038, attach: JSON.stringify({ title: 'Luật Đất đai -compressed.pdf', href: 'https://file-stal-1.dlfl.vn/x?sig=secret' }) };
  it('reads href/title from the zca quote attach JSON', () => {
    expect(extractQuoteAttachment(quote)).toEqual({ type: '46', url: 'https://file-stal-1.dlfl.vn/x?sig=secret', description: 'Luật Đất đai -compressed.pdf' });
    expect(extractQuoteAttachment({ attach: '' })).toBeNull();
    expect(extractQuoteAttachment({ attach: 'not json' })).toBeNull();
    expect(extractQuoteAttachment({ attach: JSON.stringify({ href: 'http://insecure' }) })).toBeNull();
  });
  it('a "." reply quoting a file re-reads that file; a quoted photo is re-downloaded as an image', () => {
    const msg = { id: '9', threadId: 't', text: '.', replyTo: { msgId: '8568659192038', attachment: extractQuoteAttachment(quote) } };
    expect(quotedGatewayFile(msg)).toMatchObject({ fileName: 'Luật Đất đai -compressed.pdf', quoted: true, quotedMsgId: '8568659192038' });
    const photo = { replyTo: { msgId: '1', attachment: { url: 'https://f.zdn.vn/a.jpg', description: 'a.jpg' } } };
    expect(quotedGatewayFile(photo)).toMatchObject({ fileName: 'anh-trich-dan.jpg', url: 'https://f.zdn.vn/a.jpg', quoted: true, quotedMsgId: '1' });
    const own = { replyTo: { msgId: '2', attachment: { type: 'chat.photo', url: 'https://f65-zpg-r.zdn.vn/1/203f.jpg', description: 'Ảnh FINE vừa tạo · đã lưu trong Thư viện ảnh.' } } };
    expect(quotedGatewayFile(own)).toMatchObject({ fileName: 'anh-trich-dan.jpg', quotedMsgId: '2', imageCaption: 'Ảnh FINE vừa tạo · đã lưu trong Thư viện ảnh.' });
    expect(quotedGatewayFile({ replyTo: { msgId: '3', attachment: { type: 'share.link', url: 'https://example.com/page', description: 'Trang web' } } })).toBeNull();
  });
  it('publishes the quoted file on the reply without the signed link, and never drops the reply', async () => {
    const msg = { id: '9', threadId: 't', threadType: 'dm', text: '.', replyTo: { msgId: '8568659192038', attachment: extractQuoteAttachment(quote) } };
    let seen;
    const done = await prepareGatewayMessage({ id: 'nick', owner: 'owner' }, msg, '/private/data', async () => {}, async (event, file) => { seen = file; return { key: 'k', attachment: { fileName: file.fileName, processingState: 'done', extractedText: 'Điều 1' } }; });
    expect(seen.key).toBe('quote:8568659192038');
    expect(done.message.attachments[0]).toMatchObject({ quoted: true, quotedMsgId: '8568659192038', extractedText: 'Điều 1' });
    expect(JSON.stringify(done.message)).not.toContain('sig=secret');
    const again = await prepareGatewayMessage({ id: 'nick', owner: 'owner' }, msg, '/private/data', async () => {}, async () => ({ duplicate: true }));
    expect(again.message.text).toBe('.');
    expect(again.message.attachments).toBeUndefined();
  });
});
