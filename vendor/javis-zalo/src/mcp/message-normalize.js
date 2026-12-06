/**
 * Pure helpers that normalize raw zca-js message events into the shapes used by the
 * MCP live buffer and history store. Kept dependency-light (only extractMessageText)
 * so the zca-js field mapping can be unit-tested in isolation.
 */

import { extractMessageText } from "../utils/extract-message-text.js";

/** Map a zca-js thread type (0/1) to the string label used across the buffer/history. */
export function threadTypeLabel(type) {
    return type === 0 ? "dm" : "group";
}

/**
 * Resolve a zca-js message's content into a plain-text string and a type label.
 * Text messages carry a string content; everything else is an object we flatten
 * via extractMessageText (reply/bubble/link/etc.).
 * @param {*} rawContent - msg.data.content
 * @param {string} [msgType] - msg.data.msgType
 * @returns {{ isText: boolean, text: string, type: string }}
 */
export function resolveContent(rawContent, msgType) {
    const isText = typeof rawContent === "string";
    return {
        isText,
        text: isText ? rawContent : extractMessageText(rawContent, msgType),
        type: isText ? "text" : msgType || "attachment",
    };
}

/**
 * Extract reply/quote info from a zca-js message (who/what this message replies to).
 * Note: for replies to media (image/sticker/file), `text` may be a serialized non-text
 * payload rather than plain text, mirroring how Zalo stores the quoted content.
 * @param {object} msg - Raw zca-js message event
 * @returns {{ senderId: string|null, senderName: string|null, text: string|null, msgId: string|null } | null}
 */
export function extractReplyTo(msg) {
    const q = msg.data?.quote;
    if (!q) return null;
    const attachment = extractQuoteAttachment(q);
    return {
        senderId: q.ownerId ?? null,
        senderName: q.fromD ?? null,
        text: q.msg ?? null,
        msgId: q.globalMsgId !== null && q.globalMsgId !== undefined ? String(q.globalMsgId) : null,
        ...(attachment ? { attachment } : {}),
    };
}

/**
 * FINE gateway 1.14.0: the quoted message's file (`quote.attach` is Zalo's JSON string with `href`/`title`), so a
 * reply that quotes a file can be read again from that file. Null when the quote carries no link.
 * @param {object} q - zca-js TQuote
 * @returns {{ type: string|null, url: string, description: string|null } | null}
 */
export function extractQuoteAttachment(q) {
    let attach = q?.attach;
    if (typeof attach === "string") {
        if (!attach.trim().startsWith("{")) return null;
        try { attach = JSON.parse(attach); } catch { return null; }
    }
    if (!attach || typeof attach !== "object") return null;
    const url = typeof attach.href === "string" ? attach.href : typeof attach.hdUrl === "string" ? attach.hdUrl : null;
    if (!url || !/^https:\/\//i.test(url)) return null;
    return {
        type: q.cliMsgType !== undefined && q.cliMsgType !== null ? String(q.cliMsgType) : null,
        url,
        description: typeof attach.title === "string" && attach.title.trim() ? attach.title.trim() : null,
    };
}

/**
 * Extract mentioned user IDs from a group message.
 * @param {object} msg - Raw zca-js message event
 * @returns {string[]|null} Mentioned uids, or null if none
 */
export function extractMentions(msg) {
    return Array.isArray(msg.data?.mentions) && msg.data.mentions.length > 0
        ? msg.data.mentions.map((m) => m.uid)
        : null;
}

/**
 * The non-text part of a message: its link (`content.href`: a photo, a file, the page of a link card) and Zalo's
 * `content.title`. Shared by the live buffer and the history, so a link card filed in the history keeps its link
 * (Javis field report 20/11/2026: the history kept only the page's description, the link was lost).
 * @param {*} rawContent - msg.data.content
 * @param {string} [msgType] - msg.data.msgType
 * @returns {{ type: string, url: string|null, description: string|null } | null}
 */
export function extractAttachment(rawContent, msgType) {
    if (!rawContent || typeof rawContent !== "object") return null;
    return {
        type: msgType,
        url: rawContent.href || null,
        description: rawContent.title || null,
    };
}

/**
 * Normalize a raw zca-js message event into the live buffer's message shape.
 * @param {object} msg - Raw zca-js message event
 * @param {number} [timestamp] - Receive time in ms (defaults to Date.now())
 * @returns {object} Normalized message
 */
export function normalizeMessage(msg, timestamp = Date.now()) {
    const rawContent = msg.data.content;
    const { isText, text, type } = resolveContent(rawContent, msg.data.msgType);
    return {
        id: msg.data.msgId,
        // Zalo's client-side id of the same message. Reacting to it needs both ids (zalo_add_reaction).
        cliMsgId: msg.data.cliMsgId !== null && msg.data.cliMsgId !== undefined ? String(msg.data.cliMsgId) : null,
        threadId: msg.threadId,
        threadType: threadTypeLabel(msg.type),
        senderId: msg.data.uidFrom || null,
        senderName: msg.data.dName || null,
        // Sent from THIS account (the owner's phone, staff on the same account, or an agent's own reply).
        // Consumers use it to show hand-typed replies and to drop echoes of what they just sent.
        isSelf: msg.isSelf === true,
        text,
        timestamp,
        type,
        attachment: isText ? null : extractAttachment(rawContent, msg.data.msgType),
        replyTo: extractReplyTo(msg),
        // Who was tagged, as in the history: a tag inside a link card has no "@Name" in the text to find.
        mentions: extractMentions(msg),
    };
}

/**
 * Normalize a raw zca-js message into the HistoryStore shape.
 * Unlike normalizeMessage(), this preserves the real Zalo timestamp (msg.data.ts)
 * so historical messages sort chronologically.
 * @param {object} msg - Raw zca-js message event (live or old_messages backfill)
 * @param {number} [fallbackTs] - Timestamp used when msg.data.ts is absent (defaults to Date.now())
 * @returns {object} History message
 */
export function toHistoryMessage(msg, fallbackTs = Date.now()) {
    const { isText, text, type } = resolveContent(msg.data?.content, msg.data?.msgType);
    return {
        msgId: msg.data?.msgId,
        cliMsgId: msg.data?.cliMsgId !== null && msg.data?.cliMsgId !== undefined ? String(msg.data.cliMsgId) : null,
        threadId: msg.threadId,
        threadType: threadTypeLabel(msg.type),
        senderId: msg.data?.uidFrom || null,
        senderName: msg.data?.dName || null,
        isSelf: msg.isSelf === true,
        text,
        timestamp: msg.data?.ts !== null && msg.data?.ts !== undefined ? Number(msg.data.ts) : fallbackTs,
        type,
        attachment: isText ? null : extractAttachment(msg.data?.content, msg.data?.msgType),
        replyTo: extractReplyTo(msg),
        mentions: extractMentions(msg),
    };
}
