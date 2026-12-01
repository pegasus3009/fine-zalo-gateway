import test from "node:test";
import assert from "node:assert/strict";
import { syncPushCursor } from "../src/push-cursor.mjs";

test("lần đầu gắn với MCP hiện tại, đọc từ 0", () => {
    const st = { since: 0 };
    assert.equal(syncPushCursor(st, { startedAt: 100 }), true);
    assert.equal(st.since, 0);
    assert.equal(st.cursorResets, undefined);
});

test("cùng lần khởi động MCP thì giữ con trỏ", () => {
    const st = { since: 0 };
    syncPushCursor(st, { startedAt: 100 });
    st.since = 57;
    assert.equal(syncPushCursor(st, { startedAt: 100 }), false);
    assert.equal(st.since, 57);
});

test("MCP chạy lại (bộ đệm mới) thì đặt lại con trỏ về 0 — không kẹt chờ đủ 57 tin", () => {
    const st = { since: 0 };
    syncPushCursor(st, { startedAt: 100 });
    st.since = 57;
    assert.equal(syncPushCursor(st, { startedAt: 200 }), true);
    assert.equal(st.since, 0);
    assert.equal(st.cursorResets, 1);
});
