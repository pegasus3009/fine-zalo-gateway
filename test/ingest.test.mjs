import test from "node:test";
import assert from "node:assert/strict";
import { createHash, createHmac } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import http from "node:http";
import express from "express";
import { createIngest, signBody, workerToken } from "../src/ingest.mjs";

const OWNER = "0b9c2c1e-1111-4222-8333-444455556666";
const OTHER = "9d9c2c1e-1111-4222-8333-444455556666";
const SECRET = "o".repeat(40);
const HOOK = "h".repeat(40);
const CONN = { id: "z1", owner: "user-1" };
const SHA = "ab".repeat(32);

function listen(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, "127.0.0.1", () => resolve({ server, url: `http://127.0.0.1:${server.address().port}` }));
  });
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(fn, ms = 3000) {
  const end = Date.now() + ms;
  for (;;) {
    const v = await fn();
    if (v) return v;
    if (Date.now() > end) throw new Error("until: hết giờ");
    await sleep(10);
  }
}

async function setup(options = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ing-root-"));
  const data = fs.mkdtempSync(path.join(os.tmpdir(), "ing-data-"));
  const worker = { starts: [], startedAnswers: [], stored: new Map(), releases: [], auth: [] };
  const workerSrv = await listen((req, res) => {
    const url = new URL(req.url, "http://x");
    worker.auth.push(req.headers["x-worker-auth"]);
    const reply = (status, body) => { res.writeHead(status, { "content-type": "application/json" }); res.end(JSON.stringify(body)); };
    if (req.method === "POST" && url.pathname === "/ingest/start") {
      worker.starts.push(req.headers["x-file-job"]);
      return reply(202, { started: worker.startedAnswers.length ? worker.startedAnswers.shift() : true });
    }
    if (req.method === "GET" && url.pathname === "/originals/path") {
      const rel = worker.stored.get(`${url.searchParams.get("fineOwner")}:${url.searchParams.get("sha256")}`);
      return rel ? reply(200, { path: rel }) : reply(404, { ok: false, error: "Không có bản gốc." });
    }
    if (req.method === "GET" && url.pathname === "/originals/usage") return reply(200, { bytes: 5, files: 1 });
    if (req.method === "POST" && url.pathname === "/originals/release") {
      let raw = ""; req.on("data", (c) => (raw += c)); req.on("end", () => { worker.releases.push(JSON.parse(raw)); reply(200, { refs: 0 }); });
      return;
    }
    reply(404, {});
  });
  const fine = { bodies: [], fail: [], ok: true };
  const fineSrv = await listen((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const sig = "sha256=" + createHmac("sha256", HOOK).update(`${req.headers["x-fine-timestamp"]}.${raw}`).digest("hex");
      if (sig !== req.headers["x-fine-signature"]) { res.writeHead(401); return res.end(); }
      const status = fine.fail.length ? fine.fail.shift() : 200;
      if (status === 200) fine.bodies.push({ size: Buffer.byteLength(raw), json: JSON.parse(raw) });
      res.writeHead(status); res.end("{}");
    });
  });
  const downloads = [];
  const ingest = createIngest({
    root, data, workerUrl: workerSrv.url, secret: "secret" in options ? options.secret : SECRET,
    fineUrl: fineSrv.url, webhookSecret: HOOK, domain: "zalo.example.vn", now: options.now,
    download: options.download === false ? undefined : options.download || (async (url, dest, file) => { downloads.push(url); fs.writeFileSync(dest, "noi dung"); return { size: 8, sha256: createHash("sha256").update("noi dung").digest("hex") }; }),
    ...(options.extra || {}),
  });
  const api = express.Router();
  api.use(express.json());
  const wrap = (fn) => (req, res, next) => Promise.resolve(fn(req, res, next)).catch(next);
  const connFor = (req) => { if (req.params.id !== CONN.id) throw Object.assign(new Error("Không tìm thấy kết nối"), { status: 404 }); return CONN; };
  ingest.installApi(api, { connFor, wrap });
  const app = express();
  app.use("/api", api);
  ingest.installPublic(app, { wrap });
  app.use((err, _req, res, _next) => res.status(err.status || 500).json({ error: err.message }));
  const appSrv = await listen(app);
  const ctx = {
    root, data, worker, fine, downloads, ingest, base: appSrv.url,
    post: (p, body) => fetch(appSrv.url + p, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) }),
    close: () => { for (const s of [workerSrv, fineSrv, appSrv]) { s.server.closeAllConnections?.(); s.server.close(); } },
  };
  return ctx;
}
const msg = (extra = {}) => ({ msgId: "m1", threadId: "t1", attachment: { url: "https://file-stal-1.dlfl.vn/a/bao-cao.pdf", description: "bao-cao.pdf", type: "share.file" }, ...extra });
const body = (extra = {}) => ({ fineOwner: OWNER, message: msg(), plan: { folder: "Hợp đồng", classify: null }, ...extra });
const keyOf = (m = msg()) => createHash("sha256").update(JSON.stringify([OWNER, CONN.id, m.msgId, m.attachment.url])).digest("hex");

test("ingest trả cùng jobKey cho cùng tin, không tạo tác vụ thứ hai", async () => {
  let release; const gate = new Promise((r) => { release = r; });
  let calls = 0;
  const c = await setup({ download: async (url, dest) => { calls++; await gate; fs.writeFileSync(dest, "x"); return { size: 1, sha256: SHA }; } });
  try {
    const a = await (await c.post("/api/connections/z1/ingest", body())).json();
    assert.equal(a.jobKey, keyOf());
    assert.equal(a.state.state, "downloading");
    const b = await (await c.post("/api/connections/z1/ingest", body())).json();
    assert.equal(b.jobKey, a.jobKey);
    assert.equal(b.state.state, "downloading");
    release();
    await until(() => fs.existsSync(path.join(c.root, "jobs", a.jobKey, "request.json")));
    const again = await (await c.post("/api/connections/z1/ingest", body())).json();
    assert.equal(again.jobKey, a.jobKey);
    assert.equal(calls, 1);
    assert.equal(fs.readdirSync(path.join(c.root, "jobs")).length, 1);
  } finally { c.close(); }
});

test("tin thứ hai cùng tệp khi tác vụ đang chạy: trả tác vụ đang chạy, đánh dấu đang xử lý tệp này", async () => {
  let release; const gate = new Promise((r) => { release = r; });
  let calls = 0;
  const c = await setup({ download: async (url, dest) => { calls++; await gate; fs.writeFileSync(dest, "x"); return { size: 1, sha256: SHA }; } });
  try {
    const a = await (await c.post("/api/connections/z1/ingest", body())).json();
    const second = await (await c.post("/api/connections/z1/ingest", body({ message: msg({ msgId: "m2" }) }))).json();
    assert.equal(second.jobKey, a.jobKey);
    assert.equal(second.state.alreadyProcessing, true);
    assert.equal(calls, 1);
    release();
  } finally { c.close(); }
});

test("tệp trùng nội dung với tác vụ đang chạy (URL khác): tác vụ sau báo đang xử lý tệp này, không chạy hai lần", async () => {
  const c = await setup({ download: async (url, dest) => { fs.writeFileSync(dest, "x"); return { size: 1, sha256: SHA }; } });
  try {
    const m1 = msg(); const m2 = msg({ msgId: "m2", attachment: { ...msg().attachment, url: "https://file-stal-1.dlfl.vn/b/bao-cao.pdf" } });
    const a = await (await c.post("/api/connections/z1/ingest", body({ message: m1 }))).json();
    await until(() => fs.existsSync(path.join(c.root, "jobs", a.jobKey, "request.json")));
    const b = await (await c.post("/api/connections/z1/ingest", body({ message: m2 }))).json();
    assert.notEqual(b.jobKey, a.jobKey);
    const st = await until(async () => { const s = (await (await fetch(`${c.base}/api/connections/z1/ingest/${b.jobKey}`)).json()).state; return s.state === "duplicate" ? s : null; });
    assert.equal(st.duplicateOf, a.jobKey);
    assert.equal(st.error, "Đang xử lý tệp này.");
    assert.equal(fs.existsSync(path.join(c.root, "jobs", b.jobKey, "request.json")), false);
  } finally { c.close(); }
});

test("tệp 101 MB báo lỗi tiếng Việt ngay từ bước tải", async () => {
  const c = await setup({ download: async () => { throw new Error("File vượt 100 MB."); } });
  try {
    const a = await (await c.post("/api/connections/z1/ingest", body())).json();
    const st = await until(async () => { const s = (await (await fetch(`${c.base}/api/connections/z1/ingest/${a.jobKey}`)).json()).state; return s.state === "failed" ? s : null; });
    assert.equal(st.error, "File vượt 100 MB.");
    assert.deepEqual(c.worker.starts, []);
  } finally { c.close(); }
});

test("tải xong thì ghi request.json cho bộ xử lý và gọi /ingest/start; started:false thì vòng đẩy gọi lại", async () => {
  const c = await setup();
  try {
    c.worker.startedAnswers.push(false, false);
    const a = await (await c.post("/api/connections/z1/ingest", body())).json();
    await until(() => c.worker.starts.length === 1);
    const req = JSON.parse(fs.readFileSync(path.join(c.root, "jobs", a.jobKey, "request.json"), "utf8"));
    assert.equal(req.fineOwner, OWNER);
    assert.equal(req.fileName, "bao-cao.pdf");
    assert.equal(req.source, "source.bin");
    assert.equal(req.url, undefined);
    await c.ingest.pump();
    assert.equal(c.worker.starts.length, 2);
    // Worker nhận (state.json queued -> running): vòng đẩy vẫn gọi lại khi còn queued, dừng khi đã running.
    fs.writeFileSync(path.join(c.root, "jobs", a.jobKey, "state.json"), JSON.stringify({ state: "queued" }));
    await c.ingest.pump();
    assert.equal(c.worker.starts.length, 3);
    fs.writeFileSync(path.join(c.root, "jobs", a.jobKey, "state.json"), JSON.stringify({ state: "running" }));
    await c.ingest.pump();
    assert.equal(c.worker.starts.length, 3);
  } finally { c.close(); }
});

test("xóa source.part và source.bin.part cũ trước khi chạy download-to", async () => {
  const script = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "ing-py-")), "fake.mjs");
  fs.writeFileSync(script, `
import fs from 'node:fs';
const req = JSON.parse(fs.readFileSync(0, 'utf8'));
const leftovers = [req.dest.replace(/\\.bin$/, '.part'), req.dest + '.part'].filter((p) => fs.existsSync(p));
if (leftovers.length) { console.log(JSON.stringify({ ok: false, error: 'còn tệp tạm' })); process.exit(1); }
fs.writeFileSync(req.dest, 'abc');
console.log(JSON.stringify({ ok: true, size: 3, sha256: '${"c".repeat(64)}' }));
`);
  const c = await setup({ download: false, extra: { pythonBin: process.execPath, processorPath: script } });
  try {
    const dir = path.join(c.root, "jobs", keyOf());
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "source.part"), "cu");
    fs.writeFileSync(path.join(dir, "source.bin.part"), "cu");
    const r = await c.ingest.runDownload({ url: "https://x/y", fileName: "a.pdf" }, path.join(dir, "source.bin"));
    assert.equal(r.size, 3);
    assert.equal(fs.readFileSync(path.join(dir, "source.bin"), "utf8"), "abc");
    // Đường đầy đủ: POST ingest chạy download-to thật rồi ghi request.json.
    const a = await (await c.post("/api/connections/z1/ingest", body({ message: msg({ msgId: "m7" }) }))).json();
    await until(() => fs.existsSync(path.join(c.root, "jobs", a.jobKey, "request.json")));
    assert.equal(JSON.parse(fs.readFileSync(path.join(c.root, "jobs", a.jobKey, "request.json"), "utf8")).sha256, "c".repeat(64));
    // Lỗi từ bộ tải được giữ nguyên tiếng Việt.
    fs.writeFileSync(script, "console.log(JSON.stringify({ ok: false, error: 'File vượt 100 MB.' })); process.exit(1);");
    const b = await (await c.post("/api/connections/z1/ingest", body({ message: msg({ msgId: "m8", attachment: { ...msg().attachment, url: "https://file-stal-1.dlfl.vn/z/khac.pdf" } }) }))).json();
    const st = await until(async () => { const s = (await (await fetch(`${c.base}/api/connections/z1/ingest/${b.jobKey}`)).json()).state; return s.state === "failed" ? s : null; });
    assert.equal(st.error, "File vượt 100 MB.");
  } finally { c.close(); }
});

function seedDone(c, key, { parts = [["a".repeat(16) + "-0", ["Xin chào", "tiếp"]], ["b".repeat(16) + "-1", ["x".repeat(500000)]]], state = "done" } = {}) {
  const dir = path.join(c.root, "jobs", key);
  fs.mkdirSync(path.join(dir, "text"), { recursive: true });
  const manifest = parts.map(([fileId, chunks]) => ({ fileId, name: "a.txt", sha256: SHA, parts: chunks.length, textState: "ok" }));
  for (const [fileId, chunks] of parts) chunks.forEach((t, i) => fs.writeFileSync(path.join(dir, "text", `${fileId}.${i + 1}.txt`), t));
  fs.writeFileSync(path.join(dir, "manifest.json"), JSON.stringify(manifest));
  fs.writeFileSync(path.join(dir, "state.json"), JSON.stringify({ state, done: parts.length, total: parts.length, error: null, source: { sha256: SHA, stored: true } }));
  fs.writeFileSync(path.join(dir, "request.json"), JSON.stringify({ fineOwner: OWNER, fileName: "a.zip", source: "source.bin" }));
  fs.writeFileSync(path.join(dir, "gateway.json"), JSON.stringify({ fineOwner: OWNER, connectionId: "z1", msgId: "m1", threadId: "t1", fileName: "a.zip", plan: { folder: null, classify: null } }));
}

test("vòng đẩy gửi manifest, từng phần, done theo thứ tự và mỗi body < 8 MB", async () => {
  const c = await setup();
  try {
    const key = "1".repeat(64);
    seedDone(c, key);
    await c.ingest.pump();
    const kinds = c.fine.bodies.map((b) => b.json.kind + (b.json.n ? `:${b.json.n}` : ""));
    assert.deepEqual(kinds, ["manifest", "part:1", "part:2", "part:1", "done"]);
    const first = c.fine.bodies[0].json;
    assert.equal(first.jobKey, key);
    assert.equal(first.fineOwner, OWNER);
    assert.equal(first.connectionId, "z1");
    assert.equal(first.msgId, "m1");
    assert.equal(first.state, "done");
    assert.equal(first.manifest.length, 2);
    assert.equal(c.fine.bodies[1].json.text, "Xin chào");
    for (const b of c.fine.bodies) assert.ok(b.size < 8 * 1024 * 1024);
    await c.ingest.pump();
    assert.equal(c.fine.bodies.length, 5, "đã giao hết thì không gửi lại");
  } finally { c.close(); }
});

test("tác vụ failed cũng được giao (manifest rỗng rồi done)", async () => {
  const c = await setup();
  try {
    const key = "2".repeat(64);
    const dir = path.join(c.root, "jobs", key);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "state.json"), JSON.stringify({ state: "failed", error: "File vượt 100 MB." }));
    fs.writeFileSync(path.join(dir, "gateway.json"), JSON.stringify({ fineOwner: OWNER, connectionId: "z1", msgId: "m9", threadId: "t1", fileName: "a.zip", plan: { folder: null, classify: null } }));
    await c.ingest.pump();
    assert.deepEqual(c.fine.bodies.map((b) => b.json.kind), ["manifest", "done"]);
    assert.equal(c.fine.bodies[0].json.error, "File vượt 100 MB.");
    assert.deepEqual(c.fine.bodies[0].json.manifest, []);
  } finally { c.close(); }
});

test("FINE lỗi 503 giữa chừng: lần sau gửi tiếp từ phần chưa giao", async () => {
  const c = await setup();
  try {
    const key = "3".repeat(64);
    seedDone(c, key);
    c.fine.fail.push(200, 200, 503); // manifest ok, part 1 ok, part 2 lỗi
    await c.ingest.pump();
    assert.deepEqual(c.fine.bodies.map((b) => b.json.kind), ["manifest", "part"]);
    const pointer = JSON.parse(fs.readFileSync(path.join(c.data, "ingest", `${key}.sent.json`), "utf8"));
    assert.equal(pointer.manifest, true);
    assert.equal(pointer.parts, 1);
    await c.ingest.pump();
    assert.deepEqual(c.fine.bodies.map((b) => b.json.kind + (b.json.n || "")), ["manifest", "part1", "part2", "part1", "done"]);
  } finally { c.close(); }
});

test("GET ingest trả state + manifest, hoặc một phần chữ; từ chối kết nối khác và đường dẫn lạ", async () => {
  const c = await setup();
  try {
    const key = "4".repeat(64);
    seedDone(c, key);
    const whole = await (await fetch(`${c.base}/api/connections/z1/ingest/${key}`)).json();
    assert.equal(whole.state.state, "done");
    assert.equal(whole.manifest.length, 2);
    const fid = "a".repeat(16) + "-0";
    const part = await (await fetch(`${c.base}/api/connections/z1/ingest/${key}?part=${fid}.2`)).json();
    assert.deepEqual(part, { fileId: fid, n: 2, text: "tiếp" });
    assert.equal((await fetch(`${c.base}/api/connections/z2/ingest/${key}`)).status, 404);
    assert.equal((await fetch(`${c.base}/api/connections/z1/ingest/${key}?part=../../state.json`)).status, 400);
    assert.equal((await fetch(`${c.base}/api/connections/z1/ingest/${"5".repeat(64)}`)).status, 404);
    assert.equal((await fetch(`${c.base}/api/connections/z1/ingest/..%2Fx`)).status, 400);
  } finally { c.close(); }
});

test("ingest từ chối body sai", async () => {
  const c = await setup();
  try {
    assert.equal((await c.post("/api/connections/z1/ingest", body({ fineOwner: "x" }))).status, 400);
    assert.equal((await c.post("/api/connections/z1/ingest", body({ message: { msgId: "1", threadId: "t" } }))).status, 400);
    assert.equal((await c.post("/api/connections/z1/ingest", body({ plan: { folder: 5 } }))).status, 400);
    assert.equal((await c.post("/api/connections/nope/ingest", body())).status, 404);
  } finally { c.close(); }
});

function storeOriginal(c, owner, sha, content, name = "x") {
  const rel = path.join("blobs", sha.slice(0, 2), sha);
  fs.mkdirSync(path.join(c.root, path.dirname(rel)), { recursive: true });
  fs.writeFileSync(path.join(c.root, rel), content);
  c.worker.stored.set(`${owner}:${sha}`, rel);
}
const linkOf = async (c, name = "Hợp đồng.pdf", owner = OWNER, sha = SHA) => (await (await c.post("/api/originals/link", { fineOwner: owner, sha256: sha, name })).json());

test("link tải: mở được một lần, đúng tên RFC 5987, rồi dùng lần hai trả 403", async () => {
  const c = await setup();
  try {
    storeOriginal(c, OWNER, SHA, "NOI-DUNG-GOC");
    const { url } = await linkOf(c, 'Hợp "đồng"\r\nX-Evil: 1.pdf');
    assert.match(url, /^https:\/\/zalo\.example\.vn\/o\/[\w-]+\.[\w-]+$/);
    const local = c.base + new URL(url).pathname;
    const r = await fetch(local);
    assert.equal(r.status, 200);
    assert.equal(await r.text(), "NOI-DUNG-GOC");
    const cd = r.headers.get("content-disposition");
    assert.match(cd, /^attachment; filename="[^"\r\n\\]*"; filename\*=UTF-8''[A-Za-z0-9%._~!-]+$/);
    assert.ok(!/X-Evil/i.test(r.headers.get("x-evil") || ""));
    assert.ok(cd.includes(encodeURIComponent("Hợp").toLowerCase()) || cd.includes(encodeURIComponent("Hợp")));
    assert.equal((await fetch(local)).status, 403);
    assert.deepEqual(fs.readdirSync(path.join(c.data, "link-nonces")), []);
  } finally { c.close(); }
});

test("link /o/ hết hạn, dùng lần hai, sai chữ ký đều trả 403", async () => {
  let t = 1_800_000_000_000;
  const c = await setup({ now: () => t });
  try {
    storeOriginal(c, OWNER, SHA, "ABC");
    const { url: u1 } = await linkOf(c);
    t += 601_000;
    assert.equal((await fetch(c.base + new URL(u1).pathname)).status, 403);
    t += 0;
    const { url: u2 } = await linkOf(c);
    const tok = new URL(u2).pathname.split("/").pop();
    const [payload, mac] = tok.split(".");
    const bad = `${payload}.${mac.slice(0, -2)}${mac.slice(-2) === "AA" ? "BB" : "AA"}`;
    assert.equal((await fetch(`${c.base}/o/${bad}`)).status, 403);
    const forged = Buffer.from(JSON.stringify({ ...JSON.parse(Buffer.from(payload, "base64url")), o: OTHER })).toString("base64url");
    assert.equal((await fetch(`${c.base}/o/${forged}.${mac}`)).status, 403);
    assert.equal((await fetch(`${c.base}/o/garbage`)).status, 403);
    assert.equal((await fetch(c.base + new URL(u2).pathname)).status, 200, "link thật vẫn dùng được sau các lần thử sai");
    assert.equal((await fetch(c.base + new URL(u2).pathname)).status, 403);
  } finally { c.close(); }
});

test("link /o/ của fineOwner khác không mở được tệp", async () => {
  const c = await setup();
  try {
    storeOriginal(c, OWNER, SHA, "BI-MAT");
    const { url } = await linkOf(c, "a.pdf", OTHER, SHA);
    // Chủ khác không có bản gốc này: lúc tạo link bị từ chối hoặc lúc mở không ra nội dung.
    if (url) {
      const r = await fetch(c.base + new URL(url).pathname);
      assert.notEqual(r.status, 200);
      assert.ok(!(await r.text()).includes("BI-MAT"));
    }
    const direct = await c.post("/api/originals/link", { fineOwner: OTHER, sha256: SHA, name: "a.pdf" });
    assert.equal(direct.status, 404);
  } finally { c.close(); }
});

test("thiếu ORIGINALS_SECRET: link và /o/ trả 503 tiếng Việt", async () => {
  const c = await setup({ secret: "" });
  try {
    const r = await c.post("/api/originals/link", { fineOwner: OWNER, sha256: SHA, name: "a.pdf" });
    assert.equal(r.status, 503);
    assert.match((await r.json()).error, /ORIGINALS_SECRET|liên kết/);
    assert.equal((await fetch(`${c.base}/o/a.b`)).status, 503);
  } finally { c.close(); }
});

test("link: nonce hết hạn được dọn; release và usage đi qua bộ xử lý", async () => {
  let t = 1_800_000_000_000;
  const c = await setup({ now: () => t });
  try {
    storeOriginal(c, OWNER, SHA, "ABC");
    await linkOf(c);
    assert.equal(fs.readdirSync(path.join(c.data, "link-nonces")).length, 1);
    t += 3_600_000;
    await linkOf(c);
    assert.equal(fs.readdirSync(path.join(c.data, "link-nonces")).length, 1, "nonce cũ đã bị dọn");
    const rel = await (await c.post("/api/originals/release", { fineOwner: OWNER, sha256: SHA })).json();
    assert.deepEqual(rel, { refs: 0 });
    assert.deepEqual(c.worker.releases, [{ fineOwner: OWNER, sha256: SHA }]);
    assert.deepEqual(await (await fetch(`${c.base}/api/originals/usage?fineOwner=${OWNER}`)).json(), { bytes: 5, files: 1 });
    assert.equal((await c.post("/api/originals/release", { fineOwner: "x", sha256: SHA })).status, 400);
    assert.equal((await fetch(`${c.base}/api/originals/usage?fineOwner=x`)).status, 400);
  } finally { c.close(); }
});

test("signBody ký đúng chuẩn webhook", () => {
  const mac = createHmac("sha256", "k").update("1.{}").digest("hex");
  assert.equal(signBody("{}", "1", "k"), `sha256=${mac}`);
});

test("duplicate được giao như failed: manifest (state duplicate, duplicateOf, lỗi tiếng Việt) rồi done", async () => {
  const c = await setup();
  try {
    const key = "6".repeat(64), other = "7".repeat(64);
    const dir = path.join(c.root, "jobs", key);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "state.json"), JSON.stringify({ state: "duplicate", error: "Đang xử lý tệp này.", duplicateOf: other }));
    fs.writeFileSync(path.join(dir, "gateway.json"), JSON.stringify({ fineOwner: OWNER, connectionId: "z1", msgId: "m2", threadId: "t1", fileName: "a.zip", plan: { folder: null, classify: null } }));
    await c.ingest.pump();
    assert.deepEqual(c.fine.bodies.map((b) => b.json.kind), ["manifest", "done"]);
    const m = c.fine.bodies[0].json;
    assert.equal(m.state, "duplicate");
    assert.equal(m.duplicateOf, other);
    assert.equal(m.error, "Đang xử lý tệp này.");
    assert.deepEqual(m.manifest, []);
  } finally { c.close(); }
});

test("HEAD không tiêu hao link: HEAD rồi GET vẫn 200, GET lần hai 403", async () => {
  const c = await setup();
  try {
    storeOriginal(c, OWNER, SHA, "ABC");
    const { url } = await linkOf(c);
    const local = c.base + new URL(url).pathname;
    const h = await fetch(local, { method: "HEAD" });
    assert.equal(h.status, 200);
    assert.equal(await h.text(), "");
    assert.equal((await fetch(local)).status, 200);
    assert.equal((await fetch(local)).status, 403);
    assert.equal((await fetch(local, { method: "HEAD" })).status, 403);
  } finally { c.close(); }
});

test("tác vụ running đứng yên quá 120 giây: gọi lại /ingest/start, tối đa một lần mỗi 120 giây", async () => {
  let t = Date.now();
  const c = await setup({ now: () => t });
  try {
    const key = "8".repeat(64);
    const dir = path.join(c.root, "jobs", key);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "gateway.json"), JSON.stringify({ fineOwner: OWNER, connectionId: "z1", msgId: "m3", threadId: "t1", fileName: "a.zip", plan: { folder: null, classify: null } }));
    fs.writeFileSync(path.join(dir, "request.json"), JSON.stringify({ fineOwner: OWNER, fileName: "a.zip" }));
    fs.writeFileSync(path.join(dir, "state.json"), JSON.stringify({ state: "running" }));
    await c.ingest.pump();
    assert.equal(c.worker.starts.length, 0, "mới đổi state: chưa gọi lại");
    t += 121_000;
    await c.ingest.pump();
    assert.equal(c.worker.starts.length, 1);
    await c.ingest.pump();
    assert.equal(c.worker.starts.length, 1, "chưa tới 120 giây kể từ lần gọi lại");
    t += 121_000;
    await c.ingest.pump();
    assert.equal(c.worker.starts.length, 2);
  } finally { c.close(); }
});

test("mọi lời gọi worker mang x-worker-auth = HMAC(ORIGINALS_SECRET, \"worker-api\")", async () => {
  const c = await setup();
  try {
    const want = createHmac("sha256", SECRET).update("worker-api").digest("hex");
    assert.equal(workerToken(SECRET), want);
    await c.post("/api/connections/z1/ingest", body());
    await until(() => c.worker.starts.length === 1);
    storeOriginal(c, OWNER, SHA, "ABC");
    await linkOf(c);
    await c.post("/api/originals/release", { fineOwner: OWNER, sha256: SHA });
    await fetch(`${c.base}/api/originals/usage?fineOwner=${OWNER}`);
    assert.ok(c.worker.auth.length >= 4);
    assert.ok(c.worker.auth.every((h) => h === want), JSON.stringify(c.worker.auth));
  } finally { c.close(); }
});

test("plan.unzip: boolean|null đi vào gateway.json, request.json và manifest; giá trị lạ bị từ chối", async () => {
  const c = await setup({ download: async (url, dest) => { fs.writeFileSync(dest, url); return { size: url.length, sha256: createHash("sha256").update(url).digest("hex") }; } });
  try {
    assert.equal((await c.post("/api/connections/z1/ingest", body({ plan: { folder: null, classify: null, unzip: "no" } }))).status, 400);
    const a = await (await c.post("/api/connections/z1/ingest", body({ plan: { folder: null, classify: null, unzip: false } }))).json();
    await until(() => fs.existsSync(path.join(c.root, "jobs", a.jobKey, "request.json")));
    assert.equal(JSON.parse(fs.readFileSync(path.join(c.root, "jobs", a.jobKey, "request.json"), "utf8")).unzip, false);
    assert.equal(JSON.parse(fs.readFileSync(path.join(c.root, "jobs", a.jobKey, "gateway.json"), "utf8")).plan.unzip, false);
    const m2 = msg({ msgId: "m2", attachment: { ...msg().attachment, url: "https://file-stal-1.dlfl.vn/c/x.zip" } });
    const b = await (await c.post("/api/connections/z1/ingest", body({ message: m2, plan: { folder: null, classify: null } }))).json();
    await until(() => fs.existsSync(path.join(c.root, "jobs", b.jobKey, "request.json")));
    assert.equal(JSON.parse(fs.readFileSync(path.join(c.root, "jobs", b.jobKey, "request.json"), "utf8")).unzip, null);
    fs.writeFileSync(path.join(c.root, "jobs", a.jobKey, "state.json"), JSON.stringify({ state: "done", done: 0, total: 0, error: null }));
    fs.writeFileSync(path.join(c.root, "jobs", a.jobKey, "manifest.json"), "[]");
    await c.ingest.pump();
    const manifest = c.fine.bodies.find((x) => x.json.kind === "manifest" && x.json.jobKey === a.jobKey).json;
    assert.equal(manifest.plan.unzip, false);
  } finally { c.close(); }
});

test("tác vụ failed có manifest và chữ (MẬT giữa chừng): chỉ giao manifest và done, không đẩy chữ", async () => {
  const c = await setup();
  try {
    const key = "8".repeat(64);
    seedDone(c, key, { state: "failed" });
    await c.ingest.pump();
    assert.deepEqual(c.fine.bodies.map((b) => b.json.kind), ["manifest", "done"]);
  } finally { c.close(); }
});

test("release: worker không nhận kết nối (ECONNREFUSED) trả 503 để FINE thử lại; usage vẫn 502", async () => {
  const dead = await listen(() => {});
  const port = new URL(dead.url).port;
  await new Promise((r) => dead.server.close(r));
  const c = await setup({ extra: { workerUrl: `http://127.0.0.1:${port}` } });
  try {
    const r = await c.post("/api/originals/release", { fineOwner: OWNER, sha256: SHA });
    assert.equal(r.status, 503);
    assert.equal((await fetch(`${c.base}/api/originals/usage?fineOwner=${OWNER}`)).status, 502);
  } finally { c.close(); }
});

test("chủ sở hữu mặc định của tệp chia cho worker là uid/gid 1000", async () => {
  const calls = [];
  const orig = fs.chownSync;
  fs.chownSync = (p, uid, gid) => { calls.push([uid, gid]); };
  const c = await setup();
  try {
    await c.post("/api/connections/z1/ingest", body());
    await until(() => c.worker.starts.length === 1);
    assert.ok(calls.length > 0);
    assert.ok(calls.every(([u, g]) => u === 1000 && g === 1000));
  } finally { fs.chownSync = orig; c.close(); }
});
