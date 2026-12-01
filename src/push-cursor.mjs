// Con trỏ đọc bộ đệm tin của javis-zalo cho vòng đẩy tin (push).
// Bộ đệm sống trong tiến trình MCP: MCP chạy lại (crash, đăng nhập lại, watchdog) thì con trỏ toàn cục
// quay về 0. zalo_get_messages(since) khi rỗng trả cursor = since, nên KHÔNG thể phát hiện việc chạy lại
// bằng "cursor < since" — vòng đẩy sẽ kẹt (đọc since=N trên bộ đệm mới chỉ có 1..k < N) đến khi đủ N tin mới.
// Cách đúng: gắn con trỏ với lần khởi động MCP (rt.startedAt); khác lần thì đọc lại từ 0 (chống trùng bằng msgId).
export function syncPushCursor(st, rt) {
    const start = rt?.startedAt ?? null;
    if (st.mcpStartedAt !== start) {
        const reset = st.mcpStartedAt !== undefined && st.since > 0;
        st.mcpStartedAt = start;
        st.since = 0;
        if (reset) st.cursorResets = (st.cursorResets || 0) + 1;
        return true;
    }
    return false;
}
