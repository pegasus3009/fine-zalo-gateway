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
  release(); await c.idle();
  assert.equal(seen.length, 1);
  assert.equal(c.enqueue({ owner, connectionId: "z1" }), true);
  await c.idle();
});
test("từ chối đầu vào sai", () => {
  assert.throws(() => parseTaskInput({ owner: "x", connectionId: "z" }));
  assert.deepEqual(parseTaskInput({ owner, connectionId: "z1", extra: 1 }), { owner, connectionId: "z1" });
});
