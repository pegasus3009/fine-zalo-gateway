import { installNativeJobs } from "../fine-zalo-files/gateway-jobs.mjs";
import { createIngest, signBody as hmacBody, fineIngestUrl } from "./ingest.mjs";
// FINE Zalo Gateway — chạy javis-zalo (MCP Zalo cá nhân) trên VPS, điều khiển hoàn toàn qua HTTP
// để FINE AI hiện QR, thêm/xoá tài khoản, đổi quyền ngay trên giao diện. Không cần gõ lệnh.
//
// Cách hoạt động (học theo Javis OS, server/zalo_login.py):
//  - Đăng nhập: spawn `javis-zalo login --json` với HOME riêng cho mỗi tài khoản, bắt event {"event":"qr"}.
//  - Thành công ({"event":"login_success", ownId, name}): lưu kết nối, chạy
//    `javis-zalo mcp start --http <port> --auth <token>` (chỉ nghe 127.0.0.1 trong container).
//  - Ra ngoài chỉ qua gateway: /api/* (khoá GATEWAY_SECRET, dành cho Edge Function của FINE)
//    và /mcp/:id (token riêng từng kết nối, dành cho Claude/MCP client), có lọc tool theo mức quyền.

import { syncPushCursor } from "./push-cursor.mjs";
import { netCheck, hasGlobalIpv6 } from "./net-check.mjs";
import { sanitizeQuote, isQuoteError, isToolErrorLine } from "./quote-safe.mjs";
import net from "node:net";
import express from "express";
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import dns from "node:dns";
import { prepareGatewayMessage, acknowledgeGatewayFiles, gatewayFile } from "./file-messages.mjs";
import { receiveZaloFile } from "../fine-zalo-files/gateway-files.mjs";
import { loadImage, loadFile } from "./send-image.mjs";
import { createTaskConsumer, parseTaskInput, taskTarget } from "./task-consumer.mjs";
import { pruneZaloFileCache } from "../fine-zalo-files/gateway-files.mjs";

// IPv4 của VPS có lúc không ra được máy chủ Zalo (timeout) trong khi IPv6 vẫn được.
// Container có IPv6 thì để thứ tự DNS gốc + "happy eyeballs" (thử song song v6/v4, đường nào thông dùng đường đó);
// không có IPv6 thì giữ ipv4first như cũ. Tiến trình con (javis-zalo) nhận cùng cấu hình qua NODE_OPTIONS.
const HAS_V6 = hasGlobalIpv6();
dns.setDefaultResultOrder(process.env.DNS_ORDER || (HAS_V6 ? "ipv6first" : "ipv4first"));
net.setDefaultAutoSelectFamily(true);
net.setDefaultAutoSelectFamilyAttemptTimeout(Number(process.env.FAMILY_ATTEMPT_MS || 1500));
const CHILD_NODE_OPTIONS = [process.env.NODE_OPTIONS || "", `--dns-result-order=${process.env.DNS_ORDER || (HAS_V6 ? "ipv6first" : "ipv4first")}`, "--network-family-autoselection", `--network-family-autoselection-attempt-timeout=${Number(process.env.FAMILY_ATTEMPT_MS || 1500)}`].filter(Boolean).join(" ");

const PORT = Number(process.env.PORT) || 8080;
const SECRET = process.env.GATEWAY_SECRET || "";
const DATA = process.env.DATA_DIR || "/data";
const BIN = process.env.ZALO_BIN || "javis-zalo";
const BASE_PORT = Number(process.env.MCP_BASE_PORT) || 39000;
const MAX_ACCOUNTS = Number(process.env.MAX_ACCOUNTS) || 10;
const LOGIN_TIMEOUT_MS = 180_000; // QR Zalo sống ngắn
const STORE = path.join(DATA, "connections.json");
// Đẩy tin mới sang FINE (webhook). Bỏ trống thì tắt.
const WEBHOOK_URL = process.env.FINE_WEBHOOK_URL || "";
const WEBHOOK_SECRET = process.env.FINE_WEBHOOK_SECRET || "";
const PUSH_INTERVAL_MS = Math.max(1000, Number(process.env.PUSH_INTERVAL_MS) || 1000);
const ACCOUNTS_DIR = path.join(DATA, "accounts");

if (SECRET.length < 32) {
    console.error("[gateway] Thiếu GATEWAY_SECRET (tối thiểu 32 ký tự). Dừng.");
    process.exit(1);
}
fs.mkdirSync(ACCOUNTS_DIR, { recursive: true });

// ---------- Phân quyền (giống Javis: Chỉ đọc / Ghi nháp / Toàn quyền) ----------
// Danh sách trắng: tool mới chưa biết sẽ bị chặn ở mức read/draft cho an toàn.
const READ_TOOLS = new Set([
    "zalo_get_messages", "zalo_get_history", "zalo_search_history", "zalo_list_threads",
    "zalo_search_threads", "zalo_view_media", "zalo_get_group_joins", "zalo_list_join_requests",
    "zalo_get_labels",
]);
const DRAFT_TOOLS = new Set([...READ_TOOLS, "zalo_mark_read"]);
const PERMISSIONS = ["read", "draft", "full"];
const PERM_LABEL = { read: "Chỉ đọc", draft: "Ghi nháp", full: "Toàn quyền" };
const DEFAULT_PERMISSION = PERMISSIONS.includes(process.env.DEFAULT_PERMISSION) ? process.env.DEFAULT_PERMISSION : "read";

function toolAllowed(tool, perm) {
    if (perm === "full") return true;
    return (perm === "draft" ? DRAFT_TOOLS : READ_TOOLS).has(tool);
}

// ---------- Lưu trữ kết nối ----------
let conns = [];
try {
    conns = JSON.parse(fs.readFileSync(STORE, "utf8"));
} catch {
    conns = [];
}
// Kết nối đã xoá: nhớ (owner, ownId) → id cũ để nếu chủ quét lại đúng nick thì dùng lại id
// (FINE gắn bot, hội thoại, lịch sử, tài liệu theo id kết nối). Không giữ phiên/credentials.
const RETIRED = path.join(DATA, "retired.json");
let retired = [];
try { retired = JSON.parse(fs.readFileSync(RETIRED, "utf8")); } catch { retired = []; }
function saveRetired() { fs.writeFileSync(RETIRED, JSON.stringify(retired.slice(-500), null, 2), { mode: 0o600 }); }

function save() {
    const tmp = STORE + ".tmp";
    fs.writeFileSync(tmp, JSON.stringify(conns, null, 2), { mode: 0o600 });
    fs.renameSync(tmp, STORE);
}
const findConn = (id) => conns.find((c) => c.id === id);
const pub = (c) => {
    const rt = procs.get(c.id);
    return {
        id: c.id, label: c.label, owner: c.owner, ownId: c.ownId, name: c.name,
        permission: c.permission, permissionLabel: PERM_LABEL[c.permission], createdAt: c.createdAt,
        status: rt?.child ? (rt.ready ? "running" : "starting") : rt?.stopping ? "stopped" : rt ? "restarting" : "starting",
        lastError: rt?.lastError || null,
        lastToolError: rt?.lastToolError && Date.now() - rt.lastToolError.at < 600000 ? { at: new Date(rt.lastToolError.at).toISOString(), text: rt.lastToolError.text } : null,
        push: WEBHOOK_URL ? c.push !== false : false,
        lastPushAt: pushState.get(c.id)?.lastPushAt || null,
        lastPushError: pushState.get(c.id)?.lastPushError || null,
        fileProcessing: pushState.get(c.id)?.fileProcessing || null,
        listener: listenerHealth(c.id),
    };
};
function freePort() {
    const used = new Set(conns.map((c) => c.port));
    for (let p = BASE_PORT; p < BASE_PORT + 1000; p++) if (!used.has(p)) return p;
    throw new Error("Hết cổng nội bộ");
}

// ---------- Tiến trình MCP cho từng tài khoản (tự khởi động lại khi chết) ----------
const procs = new Map(); // id -> {child, ready, restarts, startedAt, lastError, stopping, timer}

function startMcp(c) {
    const rt = procs.get(c.id) || { restarts: 0 };
    rt.stopping = false;
    rt.ready = false;
    rt.startedAt = Date.now();
    const child = spawn(BIN, ["mcp", "start", "--http", String(c.port), "--auth", c.token], {
        env: { ...process.env, HOME: c.home, USERPROFILE: c.home, NODE_OPTIONS: CHILD_NODE_OPTIONS },
        stdio: ["ignore", "ignore", "pipe"],
    });
    rt.child = child;
    let tail = "";
    child.stderr.on("data", (b) => {
        const s = b.toString();
        tail = (tail + s).slice(-2000);
        if (/listening on|MCP server ready|HTTP server started/i.test(s)) { rt.ready = true; rt.lastError = null; }
        // Lỗi một lần gọi công cụ ([mcp-tools] …) không làm nick "lỗi": ghi riêng, tự hết sau 10 phút.
        if (isToolErrorLine(s)) rt.lastToolError = { at: Date.now(), text: s.trim().slice(-300) };
        else if (/error|fail|đang được dùng|another session/i.test(s)) rt.lastError = s.trim().slice(-300);
        if (/Not logged in/i.test(s) && !rt.diagnosing) diagnose(c, rt);
    });
    child.on("error", (e) => (rt.lastError = `Không chạy được ${BIN}: ${e.message}`));
    child.on("exit", (code) => {
        rt.child = null;
        rt.ready = false;
        if (rt.stopping) return;
        if (Date.now() - rt.startedAt > 60_000) rt.restarts = 0;
        rt.restarts += 1;
        const wait = Math.min(60_000, 1000 * 2 ** Math.min(rt.restarts, 6));
        rt.lastError = rt.lastError || `MCP thoát (mã ${code}). ${tail.trim().slice(-200)}`;
        console.error(`[mcp ${c.id}] thoát mã ${code}, chạy lại sau ${wait / 1000}s`);
        rt.timer = setTimeout(() => findConn(c.id) && startMcp(findConn(c.id)), wait);
    });
    procs.set(c.id, rt);
}

// javis-zalo nuốt lỗi đăng nhập lại; chạy thử để lấy lý do thật.
let ZALO_ROOT = process.env.ZALO_ROOT || "";
function zaloRoot() {
    if (ZALO_ROOT) return ZALO_ROOT;
    try {
        const real = fs.realpathSync(process.env.ZALO_BIN_PATH || "/usr/local/bin/javis-zalo");
        ZALO_ROOT = path.resolve(path.dirname(real), "..");
    } catch { ZALO_ROOT = "/usr/local/lib/node_modules/javis-zalo"; }
    return ZALO_ROOT;
}
function diagnose(c, rt) {
    rt.diagnosing = true;
    const child = spawn(process.execPath, [path.join(path.dirname(new URL(import.meta.url).pathname), "diagnose.mjs"), zaloRoot()], {
        env: { ...process.env, HOME: c.home, USERPROFILE: c.home, NODE_OPTIONS: CHILD_NODE_OPTIONS },
        stdio: ["ignore", "pipe", "ignore"],
    });
    let out = "";
    const t = setTimeout(() => child.kill("SIGKILL"), 30_000);
    child.stdout.on("data", (b) => (out += b));
    child.on("exit", () => {
        clearTimeout(t);
        try {
            const r = JSON.parse(out.trim().split("\n").pop());
            rt.diagnosis = { ...r, at: new Date().toISOString() };
            rt.lastError = r.ok ? "Đăng nhập lại thử thì được; MCP sẽ tự chạy lại." : `Chẩn đoán [${r.step}]: ${r.msg}`;
        } catch { rt.lastError = (rt.lastError || "") + " | chẩn đoán không chạy được"; }
        setTimeout(() => (rt.diagnosing = false), 10 * 60_000); // chẩn đoán tối đa 10 phút/lần
    });
}

function stopMcp(id) {
    const rt = procs.get(id);
    if (!rt) return Promise.resolve();
    rt.stopping = true;
    clearTimeout(rt.timer);
    const child = rt.child;
    if (!child) return Promise.resolve();
    return new Promise((resolve) => {
        const t = setTimeout(() => { child.kill("SIGKILL"); resolve(); }, 5000);
        child.once("exit", () => { clearTimeout(t); resolve(); });
        child.kill("SIGTERM");
    });
}

// ---------- Đăng nhập bằng QR ----------
const logins = new Map(); // sid -> {state, qr, error, child, home, label, owner, connId, ts}

function readOwnIds(home) {
    const ids = new Set();
    const base = path.join(home, ".zalo-agent-cli");
    try {
        const data = JSON.parse(fs.readFileSync(path.join(base, "accounts.json"), "utf8"));
        const rows = Array.isArray(data) ? data : data?.accounts || [];
        for (const a of rows) if (a?.ownId) ids.add(String(a.ownId));
    } catch {}
    try {
        for (const n of fs.readdirSync(path.join(base, "credentials")))
            if (n.startsWith("cred_") && n.endsWith(".json")) ids.add(n.slice(5, -5));
    } catch {}
    return ids;
}

function startLogin({ label, owner, reloginId = null, permission = null }) {
    const active = [...logins.values()].filter((s) => s.state === "starting" || s.state === "qr");
    if (active.length >= 3) throw httpError(429, "Đang có quá nhiều lượt quét QR cùng lúc, thử lại sau.");
    if (!reloginId && conns.length >= MAX_ACCOUNTS) throw httpError(409, `Đã đạt giới hạn ${MAX_ACCOUNTS} tài khoản.`);
    const sid = crypto.randomUUID();
    const id = "z_" + crypto.randomBytes(6).toString("hex");
    const home = path.join(ACCOUNTS_DIR, id);
    fs.mkdirSync(home, { recursive: true, mode: 0o700 });
    const sess = { sid, id, state: "starting", qr: "", error: "", home, label: (label || "").slice(0, 60), owner: owner || null, ts: Date.now(), reloginId, permission: PERMISSIONS.includes(permission) ? permission : null };
    const child = spawn(BIN, ["login", "--json"], {
        env: { ...process.env, HOME: home, USERPROFILE: home, NODE_OPTIONS: CHILD_NODE_OPTIONS },
        stdio: ["ignore", "pipe", "pipe"],
    });
    sess.child = child;
    let buf = "";
    child.stdout.on("data", (b) => {
        buf += b.toString();
        let i;
        while ((i = buf.indexOf("\n")) >= 0) {
            const line = buf.slice(0, i).trim();
            buf = buf.slice(i + 1);
            if (!line.startsWith("{")) continue;
            let ev;
            try { ev = JSON.parse(line); } catch { continue; }
            const name = String(ev.event || "").toLowerCase();
            if (name === "qr" && ev.dataUrl) Object.assign(sess, { state: "qr", qr: ev.dataUrl });
            else if (name === "login_success" || (!name && ev.ownId)) finishLogin(sess, ev);
            else if (name === "login_error" || name === "error")
                fail(sess, ev.message || "Đăng nhập thất bại");
        }
    });
    child.on("error", (e) => fail(sess, `Không chạy được ${BIN}: ${e.message}`));
    child.on("exit", () => {
        if (sess.state === "starting" || sess.state === "qr") fail(sess, "QR đã hết hạn hoặc đăng nhập bị huỷ. Bấm Kết nối để tạo mã mới.");
        if (sess.state !== "done" || !sess.connId || !findConn(sess.connId)) return;
        const c = findConn(sess.connId);
        if (!sess.swap) return startMcp(c);
        // Đăng nhập lại vào kết nối cũ: giữ nguyên id (bot, hội thoại, lịch sử bên FINE gắn theo id), chỉ thay phiên.
        stopMcp(c.id).then(() => {
            const from = path.join(sess.home, ".zalo-agent-cli"), to = path.join(c.home, ".zalo-agent-cli");
            try {
                if (fs.existsSync(from)) {
                    fs.rmSync(to, { recursive: true, force: true });
                    try { fs.renameSync(from, to); } catch { fs.cpSync(from, to, { recursive: true }); }
                }
            } catch (e) { console.error(`[relogin ${c.id}] chép phiên lỗi: ${e.message}`); }
            fs.rmSync(sess.home, { recursive: true, force: true });
            const rt = procs.get(c.id); if (rt) { rt.lastError = null; rt.diagnosis = null; rt.restarts = 0; }
            startMcp(c);
        });
    });
    sess.timer = setTimeout(() => {
        if (sess.state === "starting" || sess.state === "qr") {
            fail(sess, "QR đã hết hạn (quá 3 phút).");
        }
    }, LOGIN_TIMEOUT_MS);
    logins.set(sid, sess);
    return sess;
}

function fail(sess, msg) {
    if (sess.state === "done" || sess.state === "error") return;
    Object.assign(sess, { state: "error", error: msg, qr: "" });
    clearTimeout(sess.timer);
    sess.child?.kill("SIGTERM");
    fs.rmSync(sess.home, { recursive: true, force: true });
}

function finishLogin(sess, ev) {
    const ownId = String(ev.ownId || "");
    const ids = readOwnIds(sess.home);
    if (ownId) ids.add(ownId);
    const finish = (connId, swap) => {
        Object.assign(sess, { state: "done", qr: "", connId, swap });
        clearTimeout(sess.timer);
        setTimeout(() => sess.child?.exitCode === null && sess.child.kill("SIGTERM"), 10_000);
        setTimeout(() => sess.child?.exitCode === null && sess.child.kill("SIGKILL"), 15_000);
    };
    // Kết nối lại một kết nối đã có (nút "Kết nối lại"): phải đúng nick cũ.
    if (sess.reloginId) {
        const t = findConn(sess.reloginId);
        if (!t) return fail(sess, "Kết nối cũ không còn.");
        if (t.ownId && ownId && t.ownId !== ownId) return fail(sess, `Bạn vừa quét bằng nick khác. Hãy mở app Zalo của nick "${t.name || t.label}" rồi quét lại.`);
        if (ev.name) t.name = ev.name;
        if (!t.ownId && ownId) t.ownId = ownId;
        save();
        return finish(t.id, true);
    }
    const dup = conns.find((c) => c.ownId && ids.has(c.ownId));
    if (dup) {
        // Cùng chủ quét lại đúng nick đã có → nối vào kết nối cũ, giữ nguyên bot/hội thoại/lịch sử.
        if (dup.owner && dup.owner === sess.owner) {
            if (ev.name) dup.name = ev.name;
            save();
            return finish(dup.id, true);
        }
        // Zalo chỉ giữ 1 kết nối Web mỗi nick; nick của người khác thì không cho nối chồng.
        return fail(sess, "Nick Zalo này đang được một tài khoản FINE khác kết nối. Liên hệ quản trị nếu đây là nick của bạn.");
    }
    const old = ownId && sess.owner ? retired.find((r) => r.owner === sess.owner && r.ownId === ownId && !findConn(r.id)) : null;
    if (old) { retired = retired.filter((r) => r !== old); saveRetired(); }
    const c = {
        id: old?.id || sess.id, label: sess.label || old?.label || ev.name || ownId || "Zalo", owner: sess.owner,
        ownId, name: ev.name || "", home: sess.home, port: freePort(),
        token: crypto.randomBytes(32).toString("base64url"), permission: sess.permission || DEFAULT_PERMISSION,
        createdAt: new Date().toISOString(),
    };
    conns.push(c);
    save();
    // Đóng tiến trình login trước khi mở MCP (tránh 2 phiên cùng nick); MCP bật trong handler 'exit'.
    finish(c.id, false);
}

setInterval(() => {
    const now = Date.now();
    for (const [sid, s] of logins) if (now - s.ts > 15 * 60_000) { fail(s, "hết hạn"); logins.delete(sid); }
}, 60_000).unref();

// ---------- Gọi MCP nội bộ (javis-zalo trả SSE, gateway đổi sang JSON) ----------
async function mcpForward(c, message) {
    const r = await fetch(`http://127.0.0.1:${c.port}/mcp`, {
        method: "POST",
        headers: {
            "content-type": "application/json",
            accept: "application/json, text/event-stream",
            authorization: `Bearer ${c.token}`,
        },
        body: JSON.stringify(message),
        signal: AbortSignal.timeout(120_000),
    });
    if (r.status === 202) return null; // notification
    const text = await r.text();
    if (!r.ok && !text) throw new Error(`MCP HTTP ${r.status}`);
    if ((r.headers.get("content-type") || "").includes("text/event-stream")) {
        const out = [];
        for (const block of text.split(/\r?\n\r?\n/)) {
            const data = block.split(/\r?\n/).filter((l) => l.startsWith("data:")).map((l) => l.slice(5).trimStart()).join("\n");
            if (data) try { out.push(JSON.parse(data)); } catch {}
        }
        // Lấy đúng phản hồi có id của request
        return out.find((m) => m.id !== undefined && m.id === message.id) || out[out.length - 1] || null;
    }
    return JSON.parse(text);
}

async function mcpHandle(c, message) {
    if (message?.method === "tools/call") {
        const tool = message.params?.name;
        if (!toolAllowed(tool, c.permission)) {
            return {
                jsonrpc: "2.0", id: message.id,
                result: {
                    isError: true,
                    content: [{ type: "text", text: `Tool ${tool} bị chặn: kết nối Zalo "${c.label}" đang ở mức ${PERM_LABEL[c.permission]}. Chủ tài khoản đổi quyền trong trang Kết nối của FINE AI.` }],
                },
            };
        }
    }
    const res = await mcpForward(c, message);
    if (res?.result?.tools && Array.isArray(res.result.tools))
        res.result.tools = res.result.tools.filter((t) => toolAllowed(t.name, c.permission));
    return res;
}

// ---------- Đẩy tin mới sang FINE ----------
// Mỗi PUSH_INTERVAL_MS hỏi bộ đệm nội bộ (127.0.0.1, rất nhẹ) bằng zalo_get_messages(since),
// có tin mới thì POST sang FINE_WEBHOOK_URL, ký HMAC-SHA256 bằng FINE_WEBHOOK_SECRET.
// Gửi hỏng thì giữ nguyên cursor, lần sau gửi lại (FINE phải chống trùng theo msgId).
const pushState = new Map(); // id -> {since, busy, seen:Set, lastPushAt, lastPushError}

const signBody = (body, ts) => hmacBody(body, ts, WEBHOOK_SECRET);
async function postWebhook(payload) {
    const body = JSON.stringify(payload);
    const ts = String(Math.floor(Date.now() / 1000));
    const r = await fetch(WEBHOOK_URL, {
        method: "POST",
        headers: { "content-type": "application/json", "x-fine-timestamp": ts, "x-fine-signature": signBody(body, ts) },
        body,
        signal: AbortSignal.timeout(15_000),
    });
    if (!r.ok) throw new Error(`FINE webhook HTTP ${r.status}`);
}
const msgKey = (m) => String(m.msgId || m.id || m.cliMsgId || `${m.threadId}:${m.timestamp || m.ts}:${m._cursor}`);

// ---------- Canh kết nối nghe tin ----------
// javis-zalo tự kết nối lại, nhưng phiên có thể bị đẩy ra (Zalo Web/PC mở nick ở nơi khác) hoặc kẹt.
// Mất kết nối liên tục quá LISTENER_DOWN_MS → khởi động lại MCP của nick đó (tối đa 1 lần/10 phút).
const LISTENER_DOWN_MS = Number(process.env.LISTENER_DOWN_MS || 180_000);
const listenerState = new Map(); // id -> {connected, downSince, lastChangeAt, restarts:[], lastRestartAt, events:[]}
function listenerEvent(ls, text) { ls.events.unshift({ at: new Date().toISOString(), text }); ls.events.length = Math.min(ls.events.length, 10); }
function watchListener(c, rt, sync) {
    if (!sync || typeof sync.connected !== "boolean") return;
    const ls = listenerState.get(c.id) || { connected: null, downSince: null, restarts: [], events: [] };
    listenerState.set(c.id, ls);
    const now = Date.now();
    if (sync.connected !== ls.connected) {
        listenerEvent(ls, sync.connected ? "Đã kết nối nghe tin Zalo" : "Mất kết nối nghe tin Zalo");
        ls.connected = sync.connected; ls.lastChangeAt = new Date(now).toISOString();
        ls.downSince = sync.connected ? null : now;
    }
    if (!sync.connected && ls.downSince && now - ls.downSince > LISTENER_DOWN_MS && (!ls.lastRestartAt || now - ls.lastRestartAt > 600_000)) {
        ls.lastRestartAt = now; ls.restarts.push(new Date(now).toISOString()); ls.restarts = ls.restarts.slice(-10);
        listenerEvent(ls, `Mất kết nối ${Math.round((now - ls.downSince) / 60000)} phút → tự khởi động lại`);
        console.error(`[watchdog ${c.id}] mất kết nối nghe tin > ${LISTENER_DOWN_MS / 1000}s, khởi động lại MCP`);
        ls.downSince = now;
        stopMcp(c.id).then(() => { const fresh = findConn(c.id); if (fresh) startMcp(fresh); });
    }
}
function listenerHealth(id) {
    const ls = listenerState.get(id), st = pushState.get(id);
    return {
        connected: ls?.connected ?? null,
        downSince: ls?.downSince ? new Date(ls.downSince).toISOString() : null,
        lastChangeAt: ls?.lastChangeAt || null,
        lastPollAt: st?.lastPollAt ? new Date(st.lastPollAt).toISOString() : null,
        lastMessageAt: st?.lastMessageAt || null,
        autoRestarts: ls?.restarts || [],
        events: ls?.events || [],
    };
}

async function pushTick(c) {
    const rt = procs.get(c.id);
    if (!rt?.ready || c.push === false) return;
    const st = pushState.get(c.id) || { since: 0, seen: new Set(), busy: false };
    pushState.set(c.id, st);
    // Lượt trước treo (tải tệp/MCP không trả lời) quá 2 phút → giải phóng, ghi lỗi, không để kẹt mãi.
    if (st.busy && Date.now() - (st.busySince || 0) < 120_000) return;
    if (st.busy) { st.lastPushError = "Lượt đẩy tin trước bị treo > 2 phút; đã giải phóng"; console.error(`[push ${c.id}] ${st.lastPushError}`); }
    st.busy = true;
    st.busySince = Date.now();
    // MCP chạy lại thì bộ đệm mới đánh số lại từ 1 → đọc lại từ 0 (FINE và st.seen chống trùng theo msgId).
    if (syncPushCursor(st, rt) && st.cursorResets) console.error(`[push ${c.id}] MCP đã khởi động lại; đọc lại bộ đệm từ đầu (lần ${st.cursorResets})`);
    try {
        const r = await mcpForward(c, { jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "zalo_get_messages", arguments: { since: st.since, limit: 100 } } });
        const text = r?.result?.content?.find((x) => x.type === "text")?.text;
        if (!text || r?.result?.isError) { st.lastPushError = `Đọc tin từ MCP lỗi: ${String(text || r?.error?.message || "không có phản hồi").slice(0, 200)}`; return; }
        const data = JSON.parse(text);
        st.lastPollAt = Date.now();
        watchListener(c, rt, data.sync);
        // MCP vừa khởi động lại thì cursor quay về 0 — đọc lại từ đầu, chống trùng bằng msgId.
        if (typeof data.cursor === "number" && data.cursor < st.since) { st.since = 0; return; }
        const fresh = (data.messages || []).filter((m) => !st.seen.has(msgKey(m)));
        const batch = fresh.slice(0, 3);
        if (fresh.length) {
            // Publish one message at a time: a 10 MiB binary must not overflow a batched webhook.
            for (const m of batch) {
                const prepared = await prepareGatewayMessage(c, m, DATA, async ({ state }) => { st.fileProcessing = { state, checkedAt: new Date().toISOString() }; });
                if (findConn(c.id) !== c || c.push === false) throw new Error("Kết nối đã ngắt; không đưa file lên FINE.");
                if (prepared.message) {
                    await postWebhook({ type: "zalo.messages", connectionId: c.id, owner: c.owner, label: c.label, ownId: c.ownId, messages: [prepared.message], sync: data.sync || null });
                    await acknowledgeGatewayFiles(DATA, prepared.keys);
                }
                st.seen.add(msgKey(m));
            }
            if (st.seen.size > 2000) st.seen = new Set([...st.seen].slice(-1000));
            st.lastPushAt = new Date().toISOString();
            st.lastMessageAt = st.lastPushAt;
        }
        st.lastPushError = null;
        if (typeof data.cursor === "number" && batch.length === fresh.length) st.since = data.cursor;
    } catch (e) {
        // "fetch failed" của Node giấu lý do thật trong e.cause (DNS, kết nối bị từ chối, TLS…).
        const cause = e?.cause ? ` (${[e.cause.code, e.cause.message].filter(Boolean).join(": ")})` : "";
        st.lastPushError = `${e.message}${cause}`.slice(0, 300);
        if (!st.loggedAt || Date.now() - st.loggedAt > 60_000) { st.loggedAt = Date.now(); console.error(`[push ${c.id}] ${st.lastPushError}`); }
    } finally {
        st.busy = false;
    }
}
const PUSH_ON = Boolean(WEBHOOK_URL && WEBHOOK_SECRET.length >= 32);
const pruneFiles = () => pruneZaloFileCache(path.join(DATA, "file-journal")).catch(() => console.error("[files] Chưa dọn được file tạm."));
void pruneFiles();
setInterval(pruneFiles, 600000).unref();
if (PUSH_ON) {
    setInterval(() => { for (const c of conns) pushTick(c); }, PUSH_INTERVAL_MS).unref();
    console.log(`[gateway] đẩy tin mới sang ${new URL(WEBHOOK_URL).host} mỗi ${PUSH_INTERVAL_MS / 1000}s`);
} else if (WEBHOOK_URL) {
    console.error("[gateway] Có FINE_WEBHOOK_URL nhưng FINE_WEBHOOK_SECRET < 32 ký tự: tắt đẩy tin.");
}

// ---------- HTTP ----------
const app = express();
app.disable("x-powered-by");
app.use(express.json({ limit: "40mb" }));

function httpError(status, message) { const e = new Error(message); e.status = status; return e; }
function safeEq(a, b) {
    const x = Buffer.from(a || "", "utf8"), y = Buffer.from(b || "", "utf8");
    return x.length === y.length && crypto.timingSafeEqual(x, y);
}
const wrap = (fn) => (req, res, next) => Promise.resolve(fn(req, res, next)).catch(next);

// Chỉ lộ thông tin chẩn đoán, không lộ secret: có bật đẩy tin không, đẩy về host nào, lỗi gần nhất.
// Kiểm tra đường ra máy chủ Zalo qua IPv4/IPv6 (kết quả giữ 60s, không lộ dữ liệu nick).
app.get("/net-check", async (_req, res) => { res.json(await netCheck()); });

// Số phiên bản đọc từ package.json (v1.10.1): trước đây ghi cứng nên /health báo sai sau mỗi lần nâng cấp.
const GATEWAY_VERSION = (() => { try { return JSON.parse(fs.readFileSync(new URL("../package.json", import.meta.url), "utf8")).version || "?"; } catch { return "?"; } })();
app.get("/health", (req, res) => {
    const states = [...pushState.values()];
    // FINE gọi kèm GATEWAY_SECRET → thêm id kết nối và giờ đẩy tin riêng từng nick (để phát hiện realtime chậm).
    // Không có secret thì giữ bản công khai, không lộ id.
    const trusted = SECRET && safeEq((req.headers.authorization || "").replace(/^Bearer\s+/i, ""), SECRET);
    res.json({
        ok: true,
        version: GATEWAY_VERSION,
        tasks: taskConsumer ? { ...taskConsumer.stats(), lastError: taskError } : { disabled: true, lastError: taskError },
        accounts: conns.length,
        running: conns.filter((c) => procs.get(c.id)?.ready).length,
        // Trạng thái từng nick (không lộ tên/owner): giúp chẩn đoán khi MCP không lên.
        mcp: conns.map((c) => { const p = pub(c); const d = procs.get(c.id)?.diagnosis; const l = listenerHealth(c.id); const st = pushState.get(c.id); return { ...(trusted ? { id: c.id, push: { lastPushAt: st?.lastPushAt || null, cursor: st?.since ?? null, error: st?.lastPushError || null } } : {}), status: p.status, error: p.lastError ? String(p.lastError).slice(0, 200) : null, diagnosis: d || null, listener: { connected: l.connected, downSince: l.downSince, lastPollAt: l.lastPollAt, lastMessageAt: l.lastMessageAt, autoRestarts: l.autoRestarts.length, lastEvent: l.events[0] || null } }; }),
        push: PUSH_ON ? { enabled: true, target: new URL(WEBHOOK_URL).host, lastPushAt: states.map((x) => x.lastPushAt).filter(Boolean).sort().pop() || null, cursor: states.map((x) => x.since ?? null), cursorResets: states.reduce((n, x) => n + (x.cursorResets || 0), 0), mcpStartedAt: states.map((x) => (x.mcpStartedAt ? new Date(x.mcpStartedAt).toISOString() : null)), error: states.find((x) => x.lastPushError)?.lastPushError || null }
            : { enabled: false, reason: !WEBHOOK_URL ? "thiếu FINE_WEBHOOK_URL" : "FINE_WEBHOOK_SECRET ngắn hơn 32 ký tự" },
    });
});

// --- API quản trị (chỉ Edge Function của FINE gọi, kèm GATEWAY_SECRET) ---
const api = express.Router();
api.use((req, _res, next) => {
    const tok = (req.headers.authorization || "").replace(/^Bearer\s+/i, "");
    if (!safeEq(tok, SECRET)) return next(httpError(401, "Unauthorized"));
    next();
});
// owner: id người dùng FINE (Supabase user id). Edge Function luôn truyền; gateway lọc theo owner.
const ownerOf = (req) => String(req.query.owner || req.body?.owner || "") || null;
function connFor(req) {
    const c = findConn(req.params.id);
    const owner = ownerOf(req);
    if (!c || (owner && c.owner !== owner)) throw httpError(404, "Không tìm thấy kết nối");
    return c;
}

// FINE native file-job adapter
installNativeJobs(api, { connFor, ownerOf, wrap, stateDir: path.join(DATA, "file-journal") });

// Tệp lớn (tới 100 MB): tải xuống volume bản gốc, worker ingest xử lý, gateway đẩy kết quả sang FINE và phục vụ link /o/<token>.
const ingestHub = createIngest({
    root: process.env.ORIGINALS_ROOT || "/originals", data: DATA,
    workerUrl: process.env.INGEST_WORKER_URL || "http://zalo-ingest-worker:8092",
    secret: process.env.ORIGINALS_SECRET || "", fineUrl: fineIngestUrl(), webhookSecret: WEBHOOK_SECRET, domain: process.env.DOMAIN || "",
});
ingestHub.installApi(api, { connFor, wrap });
setInterval(() => { void ingestHub.pump(); }, 3000).unref();

api.post("/logins", (req, res) => {
    const s = startLogin({ label: req.body?.label, owner: ownerOf(req), permission: req.body?.permission });
    res.status(201).json({ sid: s.sid, state: s.state });
});
api.get("/logins/:sid", (req, res) => {
    const s = logins.get(req.params.sid);
    if (!s || (ownerOf(req) && s.owner !== ownerOf(req))) throw httpError(404, "Phiên đăng nhập không tồn tại");
    const c = s.connId && findConn(s.connId);
    res.json({ state: s.state, qr: s.state === "qr" ? s.qr : "", error: s.error || null, connection: c ? pub(c) : null });
});
api.delete("/logins/:sid", (req, res) => {
    const s = logins.get(req.params.sid);
    if (s && (!ownerOf(req) || s.owner === ownerOf(req))) { fail(s, "Đã huỷ"); logins.delete(req.params.sid); }
    res.json({ ok: true });
});

api.get("/connections", (req, res) => {
    const owner = ownerOf(req);
    res.json({ connections: conns.filter((c) => !owner || c.owner === owner).map(pub) });
});
api.patch("/connections/:id", (req, res) => {
    const c = connFor(req);
    if (req.body?.permission !== undefined) {
        if (!PERMISSIONS.includes(req.body.permission)) throw httpError(400, "permission phải là read | draft | full");
        c.permission = req.body.permission;
    }
    if (typeof req.body?.label === "string" && req.body.label.trim()) c.label = req.body.label.trim().slice(0, 60);
    if (typeof req.body?.push === "boolean") c.push = req.body.push;
    save();
    res.json({ connection: pub(c) });
});
// "Kết nối lại": quét QR lại cho kết nối đã có, giữ nguyên id. Trả về sid để hỏi /logins/:sid như thường.
api.post("/connections/:id/relogin", (req, res) => {
    const c = connFor(req);
    const s = startLogin({ label: c.label, owner: c.owner, reloginId: c.id });
    res.status(201).json({ sid: s.sid, state: s.state });
});
api.post("/connections/:id/restart", wrap(async (req, res) => {
    const c = connFor(req);
    await stopMcp(c.id);
    startMcp(c);
    res.json({ connection: pub(c) });
}));
api.delete("/connections/:id", wrap(async (req, res) => {
    const c = connFor(req);
    await stopMcp(c.id);
    procs.delete(c.id);
    conns = conns.filter((x) => x.id !== c.id);
    save();
    if (c.ownId && c.owner) { retired = retired.filter((r) => r.id !== c.id); retired.push({ id: c.id, owner: c.owner, ownId: c.ownId, label: c.label, at: new Date().toISOString() }); saveRetired(); }
    fs.rmSync(c.home, { recursive: true, force: true });
    res.json({ ok: true });
}));
// Thông tin để thêm vào Claude làm custom connector (URL + token riêng của kết nối).
api.get("/connections/:id/mcp-credentials", (req, res) => {
    const c = connFor(req);
    res.json({ path: `/mcp/${c.id}`, token: c.token });
});
api.post("/connections/:id/rotate-token", wrap(async (req, res) => {
    const c = connFor(req);
    c.token = crypto.randomBytes(32).toString("base64url");
    save();
    await stopMcp(c.id);
    startMcp(c);
    res.json({ path: `/mcp/${c.id}`, token: c.token });
}));
// Đọc file đính kèm cho luồng FINE tự KÉO tin (VPS không đẩy được sang FINE).
// Nhận nguyên message từ zalo_get_messages ({id|msgId, threadId, attachment:{url,description,type}})
// hoặc {msgId, threadId, fileName, url}. Trả {fileName, mimeType, extractedText, processingState, contentBase64?}.
api.post("/connections/:id/files", wrap(async (req, res) => {
    const c = connFor(req);
    const b = req.body || {};
    const msg = b.message && typeof b.message === "object" ? b.message : { id: b.msgId, threadId: b.threadId, attachment: { url: b.url, description: b.fileName, type: b.type || "share.file" } };
    const msgId = String(msg.msgId || msg.id || "");
    const threadId = String(msg.threadId || b.threadId || "");
    const file = gatewayFile(msg);
    if (!msgId || !threadId) throw httpError(400, "Thiếu msgId/threadId của tin có file.");
    if (!file) throw httpError(422, "Tin này không có file đọc được (cần tên tệp hoặc ảnh).");
    const r = await receiveZaloFile({ owner: c.owner || "owner", connectionId: c.id, msgId, threadId }, { ...file, key: msgId }, { stateDir: path.join(DATA, "file-journal") });
    const att = r.attachment || { fileName: file.fileName, processingState: "error", processingError: "Tệp này đã được giao trước đó." };
    if (b.includeContent === false) delete att.contentBase64;
    res.json({ duplicate: r.duplicate, attachment: att });
}));
// v1.13.0: đọc tệp từ link Google Drive/Docs CÔNG KHAI mà chủ gửi trong chat (tin chat.recommended hoặc chữ có link).
// Nhận {msgId, threadId, url}. Chỉ máy chủ Google cố định, HTTPS, IP ghim; link riêng tư báo lỗi rõ, không đăng nhập.
// Trả cùng dạng /files: {duplicate, attachment:{fileName, mimeType, extractedText, processingState, contentBase64?}}.
api.post("/connections/:id/fetch-link", wrap(async (req, res) => {
    const c = connFor(req);
    const b = req.body || {};
    const msgId = String(b.msgId || "");
    const threadId = String(b.threadId || "");
    const url = String(b.url || "").trim();
    if (!/^\d{1,40}$/.test(msgId) || !/^\d{1,40}$/.test(threadId)) throw httpError(400, "Thiếu msgId/threadId hợp lệ của tin có link.");
    if (url.length > 2048 || !/^https:\/\/(?:drive|docs)\.google\.com\//i.test(url)) throw httpError(400, "Chỉ nhận link https://drive.google.com/… hoặc https://docs.google.com/…");
    const linkKey = crypto.createHash("sha256").update(url).digest("hex").slice(0, 24);
    const r = await receiveZaloFile({ owner: c.owner || "owner", connectionId: c.id, msgId, threadId }, { fileName: "google-drive-link", driveUrl: url, key: `drive:${msgId}:${linkKey}` }, { stateDir: path.join(DATA, "file-journal") });
    const att = r.attachment || { processingState: "error", processingError: "Link này đã được đọc trước đó." };
    if (b.includeContent === false) delete att.contentBase64;
    // v1.13.1: lỗi tải link chưa có tên/loại tệp thật; luôn gửi tên và mimeType để FINE hiện nguyên văn lỗi thay vì bỏ qua.
    const fileName = att.fileName && att.fileName !== "google-drive-link" ? att.fileName : "Tệp Google Drive";
    if (att.processingState === "error") console.warn(`[fetch-link ${c.id}] ${String(att.processingError || "lỗi không rõ").slice(0, 300)}`);
    res.json({ duplicate: r.duplicate, attachment: { mimeType: "application/octet-stream", ...att, fileName, source: "google-drive" } });
}));
// Gửi ảnh do FINE tạo vào Zalo: nhận contentBase64 (ưu tiên) hoặc url https, ghi vào outbox
// riêng của tài khoản rồi gọi zalo_send_file (vẫn chịu lọc quyền của kết nối), xoá tệp sau khi gửi.
api.post("/connections/:id/send-image", wrap(async (req, res) => {
    const c = connFor(req);
    const b = req.body || {};
    const threadId = String(b.threadId || "");
    if (!threadId) throw httpError(400, "Thiếu threadId");
    const threadType = Number(b.threadType) === 1 ? 1 : 0;
    const img = await loadImage(b);
    const outbox = path.join(c.home, ".zalo-agent-cli", "outbox");
    fs.mkdirSync(outbox, { recursive: true });
    const base = String(b.fileName || "fine-image").replace(/[^\p{L}\p{N}._-]+/gu, "-").replace(/\.[a-z0-9]+$/i, "").slice(0, 60) || "fine-image";
    const file = path.join(outbox, `${base}-${crypto.randomBytes(4).toString("hex")}${img.ext}`);
    fs.writeFileSync(file, img.buf, { mode: 0o600 });
    try {
        const r = await mcpHandle(c, { jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "zalo_send_file", arguments: { threadId, threadType, paths: [file], caption: String(b.caption || "").slice(0, 2000) } } });
        res.json(r?.error ? { error: r.error } : r?.result || {});
    } finally {
        // Zalo đã tải xong khi tool trả về; xoá trễ một chút cho an toàn.
        setTimeout(() => fs.rm(file, { force: true }, () => {}), 60000).unref?.();
    }
}));
// Gửi tệp kết quả (slide, báo cáo, bảng tính, PDF…) vào Zalo, cùng cơ chế outbox như send-image.
api.post("/connections/:id/send-file", wrap(async (req, res) => {
    const c = connFor(req);
    const b = req.body || {};
    const threadId = String(b.threadId || "");
    if (!threadId) throw httpError(400, "Thiếu threadId");
    const threadType = Number(b.threadType) === 1 ? 1 : 0;
    const f = await loadFile(b);
    const dir = path.join(c.home, ".zalo-agent-cli", "outbox", crypto.randomBytes(6).toString("hex"));
    fs.mkdirSync(dir, { recursive: true });
    const file = path.join(dir, `${f.base}.${f.ext}`);
    fs.writeFileSync(file, f.buf, { mode: 0o600 });
    try {
        const r = await mcpHandle(c, { jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "zalo_send_file", arguments: { threadId, threadType, paths: [file], caption: String(b.caption || "").slice(0, 2000) } } });
        res.json(r?.error ? { error: r.error } : r?.result || {});
    } finally {
        setTimeout(() => fs.rm(dir, { recursive: true, force: true }, () => {}), 120000).unref?.();
    }
}));
// Tiện cho Edge Function: không cần MCP client trong Deno.
api.get("/connections/:id/tools", wrap(async (req, res) => {
    const c = connFor(req);
    const r = await mcpHandle(c, { jsonrpc: "2.0", id: 1, method: "tools/list", params: {} });
    res.json({ tools: r?.result?.tools || [], error: r?.error || null });
}));
api.post("/connections/:id/call", wrap(async (req, res) => {
    const c = connFor(req);
    const { tool, args } = req.body || {};
    if (!tool) throw httpError(400, "Thiếu tool");
    // Tin hệ thống (join:/leave:…) không trích dẫn được → gửi thường; trích dẫn lỗi → thử lại một lần không trích dẫn.
    const safe = sanitizeQuote(tool, args || {});
    let r = await mcpHandle(c, { jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: tool, arguments: safe.args } });
    let unquoted = safe.dropped;
    if (tool === "zalo_send_message" && safe.args.replyToMsgId != null && (r?.error || r?.result?.isError) && isQuoteError(r)) {
        const { replyToMsgId: _q, ...plain } = safe.args;
        r = await mcpHandle(c, { jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: tool, arguments: plain } });
        unquoted = true;
    }
    const out = r?.error ? { error: r.error } : r?.result || {};
    if (unquoted && !r?.error) out.unquoted = true;
    res.json(out);
}));
app.use("/api", api);
ingestHub.installPublic(app, { wrap }); // /o/:token: công khai, token ký là xác thực

// --- Bộ chạy nhiệm vụ sản phẩm (ảnh/slide/tài liệu) cho FINE: POST /tasks, Bearer GATEWAY_SECRET ---
let taskConsumer = null, taskError = null;
try {
    taskConsumer = createTaskConsumer({ secret: SECRET, target: taskTarget(), onError: (e) => { taskError = { at: new Date().toISOString(), message: String(e?.message || e).slice(0, 200) }; console.error("[tasks] gián đoạn; FINE giữ tiến độ, không tự gọi AI lại:", taskError.message); } });
} catch (e) { taskError = { at: new Date().toISOString(), message: e.message }; console.error("[tasks]", e.message); }
app.post("/tasks", (req, res) => {
    const tok = (req.headers.authorization || "").replace(/^Bearer\s+/i, "");
    if (!safeEq(tok, SECRET)) return res.status(401).end();
    if (!taskConsumer) return res.status(503).json({ error: taskError?.message || "Chưa cấu hình bộ chạy nhiệm vụ" });
    let input; try { input = parseTaskInput(req.body); } catch (e) { return res.status(400).json({ error: e.message }); }
    try { const accepted = taskConsumer.enqueue(input); res.status(202).json({ accepted: true, duplicate: !accepted }); }
    catch (e) { res.status(503).json({ error: e.message }); }
});
// --- MCP công khai cho từng kết nối (Claude, Cursor…): Bearer <token riêng> ---
app.post("/mcp/:id", wrap(async (req, res) => {
    const c = findConn(req.params.id);
    const tok = (req.headers.authorization || "").replace(/^Bearer\s+/i, "");
    if (!c || !safeEq(tok, c.token)) return res.status(401).json({ jsonrpc: "2.0", id: null, error: { code: -32001, message: "Unauthorized" } });
    const body = req.body;
    if (Array.isArray(body)) {
        const out = [];
        for (const m of body) { const r = await mcpHandle(c, m); if (r) out.push(r); }
        return out.length ? res.json(out) : res.status(202).end();
    }
    const r = await mcpHandle(c, body);
    if (!r) return res.status(202).end();
    res.json(r);
}));
app.all("/mcp/:id", (_req, res) => res.status(405).set("allow", "POST").json({ error: "Stateless MCP: chỉ hỗ trợ POST" }));

app.use((err, _req, res, _next) => {
    const status = err.status || 500;
    if (status >= 500) console.error("[gateway]", err);
    res.status(status).json({ error: err.message || "Lỗi máy chủ" });
});

// ---------- Khởi động ----------
for (const c of conns) startMcp(c);
const server = app.listen(PORT, () => console.log(`[gateway] nghe cổng ${PORT}, ${conns.length} tài khoản`));

async function shutdown() {
    server.close();
    for (const s of logins.values()) s.child?.kill("SIGTERM");
    await Promise.all(conns.map((c) => stopMcp(c.id)));
    process.exit(0);
}
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
