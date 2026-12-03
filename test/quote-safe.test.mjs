import test from "node:test";
import assert from "node:assert/strict";
import { sanitizeQuote, isQuotableId, isQuoteError, isToolErrorLine } from "../src/quote-safe.mjs";

test("tin hệ thống join: không được trích dẫn", () => {
    const r = sanitizeQuote("zalo_send_message", { threadId: "1", text: "chào", replyToMsgId: "join:3122508304321485498:208247:1796267792271" });
    assert.equal(r.dropped, true);
    assert.equal(r.args.replyToMsgId, undefined);
    assert.equal(r.args.text, "chào");
});
test("tin thật giữ trích dẫn", () => {
    assert.equal(isQuotableId("8549630352837"), true);
    assert.equal(sanitizeQuote("zalo_send_message", { replyToMsgId: "8549630352837" }).dropped, false);
    assert.equal(sanitizeQuote("zalo_get_messages", { replyToMsgId: "join:x" }).dropped, false);
});
test("nhận diện lỗi trích dẫn và dòng lỗi công cụ", () => {
    assert.equal(isQuoteError({ result: { isError: true, content: [{ text: "Message x has no client id (cliMsgId), so it cannot be quoted." }] } }), true);
    assert.equal(isToolErrorLine("[mcp-tools] zalo_send_message error: Message join:… cannot be quoted."), true);
    assert.equal(isToolErrorLine("Error: Not logged in"), false);
});
