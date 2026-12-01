// Tiến trình sản phẩm Zalo (ảnh/slide/tài liệu) chạy ngay trong gateway, thay cho container riêng
// tools/fine-zalo-task-worker của FINE. FINE gọi POST /tasks (Bearer GATEWAY_SECRET), gateway trả 202
// rồi giữ kết nối đọc tiến trình FINE tới khi xong — không bị hạn 22/30 giây của webhook.
import { createHmac } from "node:crypto";

export const TASK_HOSTS = new Set(["fine-ai.lovable.app", "fineai.vn", "www.fineai.vn", "project--d1f1054c-4f2a-4504-8b67-8dbf0950191b.lovable.app"]);
export const TASK_PATH = "/api/public/jobs/fine-zalo-task";

/** Địa chỉ gọi lại FINE: FINE_TASK_URL, hoặc suy ra từ FINE_WEBHOOK_URL (đường IPv4 đã thông). */
export function taskTarget(env = process.env) {
    let raw = env.FINE_TASK_URL;
    if (!raw && env.FINE_WEBHOOK_URL) { try { raw = new URL(TASK_PATH, env.FINE_WEBHOOK_URL).href; } catch { /* bỏ qua */ } }
    raw ||= `https://project--d1f1054c-4f2a-4504-8b67-8dbf0950191b.lovable.app${TASK_PATH}`;
    const u = new URL(raw);
    if (u.protocol !== "https:" || !TASK_HOSTS.has(u.hostname) || u.pathname !== TASK_PATH) throw new Error("FINE_TASK_URL không hợp lệ");
    return u.href;
}

export function createTaskConsumer({ secret, target, fetcher = fetch, onError = () => {}, maxRunning = 2, maxActive = 20 }) {
    const active = new Map();
    const rerun = new Set();
    const queue = [];
    let running = 0;
    const drain = () => {
        while (running < maxRunning && queue.length) {
            const { key, input, resolve } = queue.shift();
            running++;
            void (async () => {
                const body = JSON.stringify(input), timestamp = String(Math.floor(Date.now() / 1000));
                const signature = createHmac("sha256", secret).update(`${timestamp}.${body}`).digest("hex");
                const response = await fetcher(target, { method: "POST", headers: { "content-type": "application/json", "x-fine-timestamp": timestamp, "x-fine-signature": `sha256=${signature}` }, body, redirect: "manual" });
                if (!response.ok || !response.body) throw new Error(`FINE từ chối nhiệm vụ (${response.status})`);
                for await (const _chunk of response.body) { /* chỉ đọc cho hết, không ghi nội dung riêng ra log */ }
            })().catch((e) => onError(e)).finally(() => {
                active.delete(key); running--; resolve();
                if (rerun.delete(key)) { let r2; const d2 = new Promise((r) => { r2 = r; }); active.set(key, d2); queue.push({ key, input, resolve: r2 }); }
                drain();
            });
        }
    };
    return {
        enqueue(input) {
            const key = taskKey(input);
            // Đang chạy cùng loại: đánh dấu chạy lại một lượt khi xong, để việc mới xếp sau không bị bỏ.
            if (active.has(key)) { rerun.add(key); return false; }
            if (active.size >= maxActive) throw new Error("Bộ chạy nhiệm vụ đang bận");
            let resolve; const done = new Promise((r) => { resolve = r; });
            active.set(key, done); queue.push({ key, input, resolve }); drain(); return true;
        },
        stats() { return { active: active.size, running, queued: queue.length }; },
        async idle() { await Promise.all([...active.values()]); },
    };
}

export function parseTaskInput(body) {
    const input = typeof body === "string" ? JSON.parse(body) : body;
    if (!/^[a-f0-9-]{36}$/i.test(input?.owner ?? "") || typeof input.connectionId !== "string" || !input.connectionId || input.connectionId.length > 200) throw new Error("Nhiệm vụ không hợp lệ");
    // FINE chọn loại việc: chat sâu chạy nền (chatDeep), một nhiệm vụ cụ thể (taskId) hoặc đối soát (reconcileOnly).
    // Trước 1.8.4 các trường này bị bỏ nên mọi lượt đánh thức đều chạy hàng sản phẩm, chat sâu nằm chờ mãi.
    const out = { owner: input.owner, connectionId: input.connectionId };
    if (input.chatDeep === true) out.chatDeep = true;
    if (input.reconcileOnly === true) out.reconcileOnly = true;
    if (typeof input.taskId === "string" && /^[a-f0-9-]{36}$/i.test(input.taskId)) out.taskId = input.taskId;
    return out;
}

/** Khoá chống trùng: mỗi nick một lượt cho từng loại việc, để chat sâu không bị lượt sản phẩm nuốt mất. */
export function taskKey(input) {
    const mode = input.chatDeep ? "deep" : input.reconcileOnly ? "reconcile" : input.taskId ? `task:${input.taskId}` : "product";
    return `${input.owner}:${input.connectionId}:${mode}`;
}
