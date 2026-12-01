import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { createTaskConsumer, taskTarget, parseTaskInput } from "../src/task-consumer.mjs";
const owner = "0b9c2c1e-1111-4222-8333-444455556666";
test("suy địa chỉ từ FINE_WEBHOOK_URL (đường IPv4 đã thông)", () => {
  assert.equal(taskTarget({ FINE_WEBHOOK_URL: "https://project--d1f1054c-4f2a-4504-8b67-8dbf0950191b.lovable.app/api/public/fine/zalo-webhook" }), "https://project--d1f1054c-4f2a-4504-8b67-8dbf0950191b.lovable.app/api/public/jobs/fine-zalo-task");
  assert.throws(() => taskTarget({ FINE_TASK_URL: "https://evil.example/api/public/jobs/fine-zalo-task" }), /không hợp lệ/);
});
test("ký HMAC đúng chuẩn webhook, đọc hết luồng, chống trùng theo nick", async () => {
  const seen = [];
  let release; const gate = new Promise(r => { release = r; });
  const fetcher = async (url, init) => {
    seen.push(init);
    const sig = createHmac("sha256", "s").update(`${init.headers["x-fine-timestamp"]}.${init.body}`).digest("hex");
    assert.equal(init.headers["x-fine-signature"], `sha256=${sig}`);
    await gate;
    return new Response("progress\n");
  };
  const c = createTaskConsumer({ secret: "s", target: "https://fineai.vn/api/public/jobs/fine-zalo-task", fetcher });
  assert.equal(c.enqueue({ owner, connectionId: "z1" }), true);
  assert.equal(c.enqueue({ owner, connectionId: "z1" }), false);
  release(); await c.idle(); await c.idle();
  // Lượt trùng lúc đang chạy không mất: chạy thêm đúng 1 lượt sau khi xong (việc mới xếp sau vẫn được xử lý).
  assert.equal(seen.length, 2);
  assert.equal(c.enqueue({ owner, connectionId: "z1" }), true);
  await c.idle();
});
test("từ chối đầu vào sai", () => {
  assert.throws(() => parseTaskInput({ owner: "x", connectionId: "z" }));
  assert.deepEqual(parseTaskInput({ owner, connectionId: "z1", extra: 1 }), { owner, connectionId: "z1" });
});

import { taskKey } from "../src/task-consumer.mjs";

test("giữ chatDeep/taskId/reconcileOnly khi chuyển cho FINE", () => {
    const owner = "11111111-1111-1111-1111-111111111111";
    assert.deepEqual(parseTaskInput({ owner, connectionId: "c", chatDeep: true }), { owner, connectionId: "c", chatDeep: true });
    assert.deepEqual(parseTaskInput({ owner, connectionId: "c", taskId: "22222222-2222-2222-2222-222222222222" }).taskId, "22222222-2222-2222-2222-222222222222");
    assert.equal(parseTaskInput({ owner, connectionId: "c", taskId: "x; drop" }).taskId, undefined);
});

test("chat sâu không bị lượt sản phẩm cùng nick nuốt mất", async () => {
    const owner = "11111111-1111-1111-1111-111111111111";
    assert.notEqual(taskKey({ owner, connectionId: "c" }), taskKey({ owner, connectionId: "c", chatDeep: true }));
    const bodies = []; let release;
    const gate = new Promise((r) => { release = r; });
    const fetcher = async (_u, init) => { bodies.push(JSON.parse(init.body)); await gate; return { ok: true, body: (async function* () {})() }; };
    const c = createTaskConsumer({ secret: "s", target: "https://x/t", fetcher });
    assert.equal(c.enqueue({ owner, connectionId: "c" }), true);
    assert.equal(c.enqueue({ owner, connectionId: "c", chatDeep: true }), true);
    assert.equal(c.enqueue({ owner, connectionId: "c", chatDeep: true }), false); // đang chạy → hẹn chạy lại 1 lượt
    release(); await c.idle(); await c.idle();
    assert.equal(bodies.filter((b) => b.chatDeep).length, 2);
    assert.equal(bodies.filter((b) => !b.chatDeep).length, 1);
});
