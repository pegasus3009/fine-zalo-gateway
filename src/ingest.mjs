// Tệp lớn: tải xuống volume bản gốc, giao cho zalo-ingest-worker (không mạng), đẩy bản kê và chữ sang FINE,
// và phục vụ bản gốc qua link ký dùng một lần. Gateway KHÔNG mở index.db: mọi việc kho đi qua worker.
import crypto from "node:crypto";
import fs from "node:fs";
import fsp from "node:fs/promises";
import path from "node:path";
import { spawn } from "node:child_process";
import { gatewayFile } from "./file-messages.mjs";

const KEY_RE = /^[a-f0-9]{64}$/;
const SHA_RE = /^[a-f0-9]{64}$/;
const UUID_RE = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;
const FILE_ID_RE = /^[0-9a-f]{16}-\d{1,4}$/;
const NONCE_RE = /^[0-9a-f]{32}$/;
const MAX_BODY = 8 * 1024 * 1024;
const LINK_SECONDS = 600;
const FINAL = new Set(["done", "failed", "duplicate"]);
const STALE_MS = 120_000;
const ACTIVE_MSG = "Đang xử lý tệp này.";
const WORKER_DOWN = "Bộ lưu bản gốc chưa sẵn sàng; thử lại sau.";

function httpError(status, message) { return Object.assign(new Error(message), { status }); }

/** Chữ ký webhook FINE: sha256=HMAC(secret, `${ts}.${body}`). */
export function signBody(body, ts, secret) {
  return "sha256=" + crypto.createHmac("sha256", secret).update(`${ts}.${body}`).digest("hex");
}

/** Khóa xác thực gọi zalo-ingest-worker: HMAC(ORIGINALS_SECRET, "worker-api"), gửi trong x-worker-auth (ingest_service.py worker_token). */
export function workerToken(secret) {
  return secret ? crypto.createHmac("sha256", secret).update("worker-api").digest("hex") : "";
}

/** Tên tải về an toàn cho tiêu đề HTTP: bỏ ký tự điều khiển, dấu nháy, gạch chéo, chấm phẩy; mã hóa RFC 5987. */
export function contentDisposition(name) {
  const clean = String(name || "").normalize("NFC").replace(/[\x00-\x1f\x7f"\\/;:<>|?*]/g, "_").replace(/\s+/g, " ").trim().slice(0, 180) || "tep";
  const ascii = clean.replace(/[^\x20-\x7e]/g, "_").replace(/%/g, "_");
  const encoded = encodeURIComponent(clean).replace(/['()*]/g, (ch) => "%" + ch.charCodeAt(0).toString(16).toUpperCase());
  return `attachment; filename="${ascii}"; filename*=UTF-8''${encoded}`;
}

function readJson(file, fallback) {
  try { return JSON.parse(fs.readFileSync(file, "utf8")); } catch { return fallback; }
}
function writeJson(file, data) {
  const tmp = `${file}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
  const fd = fs.openSync(tmp, "w", 0o660);
  try { fs.writeFileSync(fd, JSON.stringify(data)); fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  fs.renameSync(tmp, file);
}

export function createIngest(opts) {
  const root = path.resolve(opts.root || process.env.ORIGINALS_ROOT || "/originals");
  const data = opts.data;
  const workerUrl = String(opts.workerUrl || "http://zalo-ingest-worker:8092").replace(/\/+$/, "");
  const secret = opts.secret || "";
  const fineUrl = opts.fineUrl || "";
  const webhookSecret = opts.webhookSecret || "";
  const domain = opts.domain || "";
  const now = opts.now || Date.now;
  const pythonBin = opts.pythonBin || "python3";
  const processorPath = opts.processorPath || new URL("../fine-zalo-files/processor.py", import.meta.url).pathname;
  // Gateway (user node) và worker cùng chạy uid 1000 trên volume fine-originals (docker-compose.yml).
  const workerOwner = opts.workerOwner ?? { uid: 1000, gid: 1000 };
  const workerAuth = { "x-worker-auth": workerToken(secret) };
  const jobsDir = path.join(root, "jobs");
  const sentDir = path.join(data, "ingest");
  const nonceDir = path.join(data, "link-nonces");
  const downloading = new Set();
  const byIdentity = new Map(); // fineOwner+nguồn tệp -> jobKey (chống chạy hai lần cùng tệp)
  const kicked = new Map(); // jobKey -> lần gọi lại /ingest/start cho tác vụ running bị đứng
  const bySha = new Map(); // fineOwner+sha256 -> jobKey

  const jobPath = (key, ...rest) => path.join(jobsDir, key, ...rest);
  const shareWithWorker = (p) => { try { fs.chownSync(p, workerOwner.uid, workerOwner.gid); } catch { /* không phải root: bỏ qua */ } };

  // ---------- tải xuống ----------
  /** Chạy `processor.py download-to`; xóa tệp .part cũ trước (download-to mở O_EXCL). */
  function runDownload(file, dest) {
    for (const stale of [dest.replace(/\.[^./]+$/, ".part"), dest + ".part"]) fs.rmSync(stale, { force: true });
    return new Promise((resolve, reject) => {
      const child = spawn(pythonBin, [processorPath, "download-to"], { stdio: ["pipe", "pipe", "ignore"], env: { PATH: process.env.PATH || "/usr/bin:/bin", HOME: "/tmp", LANG: "C.UTF-8" } });
      let out = "";
      const timer = setTimeout(() => child.kill("SIGKILL"), 330_000);
      child.stdout.on("data", (c) => { if (out.length < 65536) out += c; });
      child.on("error", () => { clearTimeout(timer); reject(new Error("Chưa tải được tệp; thử lại sau.")); });
      child.on("close", () => {
        clearTimeout(timer);
        let result = null;
        try { result = JSON.parse(out.trim().split("\n").pop()); } catch { /* để báo lỗi chung */ }
        if (result?.ok) return resolve({ size: result.size, sha256: result.sha256 });
        reject(new Error(typeof result?.error === "string" && result.error ? result.error : "Chưa tải được tệp; thử lại sau."));
      });
      child.stdin.on("error", () => {});
      child.stdin.end(JSON.stringify({ fileName: file.fileName, url: file.url, dest }));
    });
  }
  const download = opts.download || ((_url, dest, file) => runDownload(file, dest));

  // ---------- trạng thái ----------
  function stateOf(key) {
    const state = readJson(jobPath(key, "state.json"), null);
    if (state) return state;
    if (fs.existsSync(jobPath(key, "request.json"))) return { state: "queued", done: 0, total: 0, error: null };
    if (downloading.has(key) || !fs.existsSync(jobPath(key, "gateway.json"))) return { state: "downloading", done: 0, total: 0, error: null };
    // Gateway khởi động lại giữa lúc tải: tệp tạm không dùng được.
    const failed = { state: "failed", done: 0, total: 0, error: "Gateway khởi động lại giữa lúc tải; anh gửi lại tệp giúp em." };
    writeJson(jobPath(key, "state.json"), failed);
    shareWithWorker(jobPath(key, "state.json"));
    return failed;
  }
  const isActive = (key) => !FINAL.has(stateOf(key).state);

  function failJob(key, error, extra = {}) {
    const dir = jobPath(key);
    fs.rmSync(path.join(dir, "source.bin"), { force: true });
    writeJson(path.join(dir, "state.json"), { state: "failed", done: 0, total: 0, error, ...extra });
    shareWithWorker(path.join(dir, "state.json"));
  }

  async function startWorker(key) {
    try {
      const r = await fetch(`${workerUrl}/ingest/start`, { method: "POST", headers: { ...workerAuth, "x-file-job": key }, signal: AbortSignal.timeout(10_000) });
      const body = await r.json().catch(() => ({}));
      return Boolean(body.started);
    } catch { return false; }
  }

  async function runJob(key, file, meta) {
    const dir = jobPath(key);
    const dest = path.join(dir, "source.bin");
    try {
      let got;
      if (file.url) got = await download(file.url, dest, file);
      else {
        const bytes = Buffer.from(file.contentBase64, "base64");
        if (bytes.length > 104857600) throw new Error("Tệp vượt 100 MB.");
        fs.writeFileSync(dest, bytes, { mode: 0o660 });
        got = { size: bytes.length, sha256: crypto.createHash("sha256").update(bytes).digest("hex") };
      }
      const dupKey = bySha.get(`${meta.fineOwner}:${got.sha256}`);
      if (dupKey && dupKey !== key && isActive(dupKey)) {
        fs.rmSync(dest, { force: true });
        writeJson(path.join(dir, "state.json"), { state: "duplicate", done: 0, total: 0, error: ACTIVE_MSG, duplicateOf: dupKey });
        shareWithWorker(path.join(dir, "state.json"));
        return;
      }
      bySha.set(`${meta.fineOwner}:${got.sha256}`, key);
      shareWithWorker(dest);
      writeJson(path.join(dir, "request.json"), { fineOwner: meta.fineOwner, fileName: file.fileName, source: "source.bin", sha256: got.sha256, size: got.size, unzip: meta.plan.unzip ?? null });
      shareWithWorker(path.join(dir, "request.json"));
      shareWithWorker(dir);
    } catch (error) {
      failJob(key, String(error?.message || "Chưa tải được tệp.").slice(0, 300));
      return;
    } finally {
      downloading.delete(key);
    }
    await startWorker(key);
  }

  async function ingest(conn, input) {
    const fineOwner = input?.fineOwner;
    if (typeof fineOwner !== "string" || !UUID_RE.test(fineOwner)) throw httpError(400, "fineOwner không hợp lệ.");
    const message = input.message;
    if (!message || typeof message !== "object") throw httpError(400, "Thiếu tin nhắn.");
    const file = gatewayFile(message);
    if (!file || (!file.url && !file.contentBase64)) throw httpError(400, "Tin nhắn không có tệp để lưu.");
    const plan = input.plan ?? { folder: null, classify: null, unzip: null };
    // unzip false ("không giải nén"): ZIP được cất nguyên một bản gốc, không mở các tệp con.
    const okUnzip = plan.unzip === undefined || plan.unzip === null || typeof plan.unzip === "boolean";
    const okFolder = plan.folder === null || (typeof plan.folder === "string" && plan.folder.length <= 300);
    const okClassify = plan.classify === null || (Array.isArray(plan.classify) && plan.classify.length <= 100 && plan.classify.every((x) => typeof x === "string" && x.length <= 100));
    if (typeof plan !== "object" || !okFolder || !okClassify || !okUnzip) throw httpError(400, "Yêu cầu lưu không hợp lệ.");
    const msgId = String(message.msgId || message.id || message.cliMsgId || "");
    const source = file.url || file.fileName;
    const key = crypto.createHash("sha256").update(JSON.stringify([fineOwner, conn.id, msgId, source])).digest("hex");
    const existing = () => ({ jobKey: key, state: stateOf(key) });
    if (fs.existsSync(jobPath(key))) return existing();
    const identity = crypto.createHash("sha256").update(JSON.stringify([fineOwner, source])).digest("hex");
    const sameFile = byIdentity.get(identity);
    if (sameFile && sameFile !== key && fs.existsSync(jobPath(sameFile)) && isActive(sameFile)) {
      return { jobKey: sameFile, state: { ...stateOf(sameFile), alreadyProcessing: true, error: ACTIVE_MSG } };
    }
    await fsp.mkdir(jobsDir, { recursive: true, mode: 0o770 });
    try { await fsp.mkdir(jobPath(key), { mode: 0o770 }); } catch (error) { if (error.code === "EEXIST") return existing(); throw error; }
    downloading.add(key);
    byIdentity.set(identity, key);
    shareWithWorker(jobPath(key));
    const meta = { fineOwner, connectionId: conn.id, msgId, threadId: String(message.threadId || ""), fileName: file.fileName, plan: { folder: plan.folder ?? null, classify: plan.classify ?? null, unzip: plan.unzip ?? null }, createdAt: new Date(now()).toISOString() };
    writeJson(jobPath(key, "gateway.json"), meta);
    runJob(key, file, meta).catch(() => {});
    return { jobKey: key, state: { state: "downloading", done: 0, total: 0, error: null } };
  }

  function jobOf(conn, key) {
    if (!KEY_RE.test(key)) throw httpError(400, "Mã tác vụ không hợp lệ.");
    const meta = readJson(jobPath(key, "gateway.json"), null);
    if (!meta || meta.connectionId !== conn.id) throw httpError(404, "Không tìm thấy tác vụ.");
    return meta;
  }

  // ---------- đẩy sang FINE ----------
  async function postFine(payload) {
    const text = JSON.stringify(payload);
    if (Buffer.byteLength(text) >= MAX_BODY) throw new Error("Phần dữ liệu vượt 8 MB.");
    const ts = String(Math.floor(now() / 1000));
    const r = await fetch(fineUrl, { method: "POST", headers: { "content-type": "application/json", "x-fine-timestamp": ts, "x-fine-signature": signBody(text, ts, webhookSecret) }, body: text, signal: AbortSignal.timeout(20_000) });
    if (!r.ok) throw new Error(`FINE ingest HTTP ${r.status}`);
  }

  async function deliver(key) {
    const pointerFile = path.join(sentDir, `${key}.sent.json`);
    const pointer = readJson(pointerFile, { manifest: false, parts: 0, done: false });
    if (pointer.done) return;
    const meta = readJson(jobPath(key, "gateway.json"), null);
    if (!meta) return;
    const state = stateOf(key);
    if (state.state !== "done" && state.state !== "failed" && state.state !== "duplicate") return;
    const manifest = readJson(jobPath(key, "manifest.json"), []);
    const save = () => writeJson(pointerFile, pointer);
    if (!pointer.manifest) {
      await postFine({ kind: "manifest", jobKey: key, fineOwner: meta.fineOwner, connectionId: meta.connectionId, msgId: meta.msgId, threadId: meta.threadId, fileName: meta.fileName, plan: meta.plan, state: state.state, error: state.error ?? null, source: state.source ?? null, ...(state.duplicateOf ? { duplicateOf: state.duplicateOf } : {}), manifest });
      pointer.manifest = true; save();
    }
    // Chỉ tác vụ done mới có chữ để giao: tác vụ failed (kể cả MẬT) hay duplicate không đẩy chữ của tệp nào.
    let index = 0;
    for (const row of state.state === "done" ? manifest : []) {
      for (let n = 1; n <= (row.parts || 0); n++, index++) {
        if (index < pointer.parts) continue;
        let text;
        try { text = fs.readFileSync(jobPath(key, "text", `${row.fileId}.${n}.txt`), "utf8"); } catch { throw new Error("Thiếu phần chữ của tác vụ."); }
        await postFine({ kind: "part", jobKey: key, fileId: row.fileId, n, text });
        pointer.parts = index + 1; save();
      }
    }
    await postFine({ kind: "done", jobKey: key });
    pointer.done = true; save();
  }

  let pumping = false;
  /** Một lượt: gọi lại /ingest/start cho tác vụ còn xếp hàng, rồi giao kết quả tác vụ done/failed chưa giao hết. */
  async function pump() {
    if (pumping) return;
    pumping = true;
    try {
      let keys = [];
      try { keys = fs.readdirSync(jobsDir).filter((k) => KEY_RE.test(k)); } catch { return; }
      fs.mkdirSync(sentDir, { recursive: true });
      for (const key of keys) {
        try {
          if (readJson(path.join(sentDir, `${key}.sent.json`), {}).done) continue;
          if (!fs.existsSync(jobPath(key, "gateway.json"))) continue;
          const state = stateOf(key);
          if (state.state === "queued" && fs.existsSync(jobPath(key, "request.json"))) await startWorker(key);
          else if (state.state === "running" && now() - fs.statSync(jobPath(key, "state.json")).mtimeMs > STALE_MS && now() - (kicked.get(key) || 0) > STALE_MS) {
            // Worker khởi động lại giữa chừng thì state.json đứng yên: gọi lại /ingest/start (worker chỉ chạy một tác vụ mỗi lần, đang chạy thật thì trả started:false).
            kicked.set(key, now());
            await startWorker(key);
          } else if (FINAL.has(state.state) && fineUrl && webhookSecret.length >= 32) await deliver(key);
        } catch (error) {
          if (!pump.lastLog || Date.now() - pump.lastLog > 60_000) { pump.lastLog = Date.now(); console.error(`[ingest ${key.slice(0, 8)}] ${String(error.message).slice(0, 200)}`); }
        }
      }
    } finally { pumping = false; }
  }

  // ---------- link bản gốc ----------
  const linkReady = () => secret.length >= 32;
  const mac = (payload) => crypto.createHmac("sha256", secret).update(payload).digest();
  function pruneNonces() {
    const cutoff = Math.floor(now() / 1000);
    let names = [];
    try { names = fs.readdirSync(nonceDir); } catch { return; }
    for (const name of names) {
      const exp = Number(name.split(".")[0]);
      if (!Number.isFinite(exp) || exp < cutoff) fs.rmSync(path.join(nonceDir, name), { force: true });
    }
  }
  function verifyToken(token) {
    const parts = String(token).split(".");
    if (parts.length !== 2 || token.length > 2048) return null;
    const given = Buffer.from(parts[1], "base64url");
    const want = mac(parts[0]);
    if (given.length !== want.length || !crypto.timingSafeEqual(given, want)) return null;
    let body; try { body = JSON.parse(Buffer.from(parts[0], "base64url").toString("utf8")); } catch { return null; }
    if (!body || typeof body.o !== "string" || !UUID_RE.test(body.o) || !SHA_RE.test(String(body.s)) || typeof body.n !== "string" || !NONCE_RE.test(String(body.nonce)) || !Number.isInteger(body.exp)) return null;
    return body;
  }
  async function workerJson(url, init = {}, { notSentStatus = 502 } = {}) {
    let r;
    try { r = await fetch(`${workerUrl}${url}`, { ...init, headers: { ...(init.headers || {}), ...workerAuth }, signal: AbortSignal.timeout(15_000) }); }
    catch (error) {
      // ECONNREFUSED/ENOTFOUND: yêu cầu chưa rời gateway, chắc chắn chưa có gì thay đổi ở worker.
      const codes = [error?.code, error?.cause?.code, ...(error?.cause?.errors || []).map((e) => e?.code)];
      throw httpError(codes.some((code) => code === "ECONNREFUSED" || code === "ENOTFOUND") ? notSentStatus : 502, WORKER_DOWN);
    }
    const bodyJson = await r.json().catch(() => ({}));
    return { status: r.status, body: bodyJson };
  }
  async function lookupPath(owner, sha) {
    const r = await workerJson(`/originals/path?fineOwner=${encodeURIComponent(owner)}&sha256=${encodeURIComponent(sha)}`);
    if (r.status === 404) throw httpError(404, "Không có bản gốc.");
    if (r.status !== 200 || typeof r.body.path !== "string") throw httpError(502, WORKER_DOWN);
    const full = path.resolve(root, r.body.path);
    if (!full.startsWith(root + path.sep)) throw httpError(502, WORKER_DOWN);
    return full;
  }
  const needSecret = () => { if (!linkReady()) throw httpError(503, "Chưa cấu hình ORIGINALS_SECRET nên chưa tạo được liên kết tải bản gốc."); };

  // ---------- gắn route ----------
  function installApi(api, { connFor, wrap }) {
    api.post("/connections/:id/ingest", wrap(async (req, res) => {
      const conn = connFor(req);
      res.json(await ingest(conn, req.body));
    }));
    api.get("/connections/:id/ingest/:jobKey", wrap(async (req, res) => {
      const conn = connFor(req);
      jobOf(conn, req.params.jobKey);
      const key = req.params.jobKey;
      if (req.query.part === undefined) return res.json({ state: stateOf(key), manifest: readJson(jobPath(key, "manifest.json"), []) });
      const m = /^([0-9a-f]{16}-\d{1,4})\.(\d{1,4})$/.exec(String(req.query.part));
      if (!m || !FILE_ID_RE.test(m[1])) throw httpError(400, "Phần chữ không hợp lệ.");
      let text;
      try { text = fs.readFileSync(jobPath(key, "text", `${m[1]}.${m[2]}.txt`), "utf8"); } catch { throw httpError(404, "Không có phần chữ này."); }
      res.json({ fileId: m[1], n: Number(m[2]), text });
    }));
    api.post("/originals/link", wrap(async (req, res) => {
      needSecret();
      const { fineOwner, sha256, name } = req.body || {};
      if (typeof fineOwner !== "string" || !UUID_RE.test(fineOwner) || typeof sha256 !== "string" || !SHA_RE.test(sha256)) throw httpError(400, "fineOwner hoặc sha256 không hợp lệ.");
      if (!domain) throw httpError(503, "Chưa cấu hình tên miền (DOMAIN) nên chưa tạo được liên kết tải.");
      await lookupPath(fineOwner, sha256); // chỉ ký link cho bản gốc có thật của đúng chủ
      const exp = Math.floor(now() / 1000) + LINK_SECONDS;
      const nonce = crypto.randomBytes(16).toString("hex");
      fs.mkdirSync(nonceDir, { recursive: true, mode: 0o700 });
      pruneNonces();
      fs.writeFileSync(path.join(nonceDir, `${exp}.${nonce}`), "", { mode: 0o600 });
      const payload = Buffer.from(JSON.stringify({ o: fineOwner, s: sha256, n: String(name || "tep").slice(0, 180), exp, nonce })).toString("base64url");
      res.json({ url: `https://${domain}/o/${payload}.${mac(payload).toString("base64url")}`, expiresAt: exp });
    }));
    api.post("/originals/release", wrap(async (req, res) => {
      const { fineOwner, sha256 } = req.body || {};
      if (typeof fineOwner !== "string" || !UUID_RE.test(fineOwner) || typeof sha256 !== "string" || !SHA_RE.test(sha256)) throw httpError(400, "fineOwner hoặc sha256 không hợp lệ.");
      const r = await workerJson("/originals/release", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ fineOwner, sha256 }) }, { notSentStatus: 503 });
      res.status(r.status).json(r.body);
    }));
    api.get("/originals/usage", wrap(async (req, res) => {
      const owner = String(req.query.fineOwner || "");
      if (!UUID_RE.test(owner)) throw httpError(400, "fineOwner không hợp lệ.");
      const r = await workerJson(`/originals/usage?fineOwner=${encodeURIComponent(owner)}`);
      res.status(r.status).json(r.body);
    }));
  }

  function installPublic(app, { wrap }) {
    app.get("/o/:token", wrap(async (req, res) => {
      needSecret();
      const body = verifyToken(req.params.token);
      if (!body || body.exp < Math.floor(now() / 1000)) throw httpError(403, "Liên kết không hợp lệ hoặc đã hết hạn.");
      const full = await lookupPath(body.o, body.s);
      const head = req.method === "HEAD"; // HEAD và bộ xem trước link không được tiêu hao link dùng một lần
      if (head) {
        if (!fs.existsSync(path.join(nonceDir, `${body.exp}.${body.nonce}`))) throw httpError(403, "Liên kết đã dùng hoặc không hợp lệ.");
      } else try { fs.unlinkSync(path.join(nonceDir, `${body.exp}.${body.nonce}`)); } catch { throw httpError(403, "Liên kết đã dùng hoặc không hợp lệ."); }
      let stat;
      try { stat = fs.statSync(full); if (!stat.isFile()) throw new Error(); } catch { throw httpError(404, "Không có bản gốc."); }
      res.set({ "Content-Type": "application/octet-stream", "Content-Length": String(stat.size), "Content-Disposition": contentDisposition(body.n), "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" });
      if (head) return res.end();
      const stream = fs.createReadStream(full);
      stream.on("error", () => res.destroy());
      stream.pipe(res);
    }));
  }

  return { installApi, installPublic, pump, runDownload, ingest, stateOf };
}

export function fineIngestUrl(env = process.env) {
  if (env.FINE_INGEST_URL) return env.FINE_INGEST_URL;
  const hook = env.FINE_WEBHOOK_URL || "";
  return hook.includes("zalo-webhook") ? hook.replace("zalo-webhook", "zalo-ingest") : "";
}
