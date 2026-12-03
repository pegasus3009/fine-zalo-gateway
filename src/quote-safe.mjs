// Trích dẫn (reply) chỉ hợp lệ với tin thật có cliMsgId. Sự kiện hệ thống (join:/leave:/reaction:/undo:…)
// có msgId tổng hợp → javis-zalo báo "has no client id (cliMsgId), so it cannot be quoted".
export function isQuotableId(id) {
    return typeof id === "string" ? /^\d{5,}$/.test(id) : typeof id === "number" && Number.isSafeInteger(id) && id > 0;
}
/** Bỏ replyToMsgId không trích dẫn được; trả {args, dropped}. */
export function sanitizeQuote(tool, args) {
    if (tool !== "zalo_send_message" || !args || args.replyToMsgId == null) return { args, dropped: false };
    if (isQuotableId(args.replyToMsgId)) return { args, dropped: false };
    const { replyToMsgId: _drop, ...rest } = args;
    return { args: rest, dropped: true };
}
export function isQuoteError(r) {
    const t = JSON.stringify(r?.error || r?.result || r || "");
    return /cannot be quoted|cliMsgId|quote/i.test(t) && /error|isError/i.test(t);
}
/** Lỗi công cụ (một lần gọi) — không phải lỗi tiến trình MCP. */
export const isToolErrorLine = (s) => /\[mcp-tools\]/i.test(s);
