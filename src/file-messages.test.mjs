import { describe, expect, it } from 'vitest';
import { gatewayFile, prepareGatewayMessage } from './file-messages.mjs';

describe('javis-zalo gateway attachment integration', () => {
  it('reads the real v1.14.0 attachment.url/description payload', () => {
    expect(gatewayFile({ attachment: { type: 'share.file', url: 'https://file.zadn.vn/file', description: 'bao-cao.doc' } })).toEqual({ fileName: 'bao-cao.doc', url: 'https://file.zadn.vn/file' });
  });
  it('does not download ordinary link cards', () => { expect(gatewayFile({ attachment: { url: 'https://example.com', description: 'Tin tức hôm nay' } })).toBeNull(); });
  it('recognizes Zalo photo URLs without a descriptive filename', () => { expect(gatewayFile({ attachment: { type: 'chat.photo', url: 'https://file.zadn.vn/photo.png' } })?.fileName).toBe('anh-zalo.png'); });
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