// Chẩn đoán vì sao `javis-zalo mcp start` báo "Not logged in" (autoLogin của javis-zalo nuốt lỗi).
// Chạy với HOME = thư mục phiên của nick. In ra 1 dòng JSON.
import path from "node:path";
const root = process.argv[2];
const imp = (p) => import(path.join(root, "src/core", p));
const out = (o) => { console.log(JSON.stringify(o)); process.exit(0); };
try {
    const { getActive, listAccounts } = await imp("accounts.js");
    const { loadCredentials } = await imp("credentials.js");
    const { loginWithCredentials } = await imp("zalo-client.js");
    const a = getActive();
    if (!a) out({ ok: false, step: "account", msg: `Không có tài khoản active (accounts.json có ${listAccounts().length} mục)` });
    const c = loadCredentials(a.ownId);
    if (!c) out({ ok: false, step: "credentials", msg: `Thiếu file credentials cho ${a.ownId}` });
    try {
        await loginWithCredentials(c, a.proxy || null);
        out({ ok: true, step: "login" });
    } catch (e) {
        out({ ok: false, step: "login", msg: String(e?.message || e).slice(0, 300) });
    }
} catch (e) {
    out({ ok: false, step: "import", msg: String(e?.message || e).slice(0, 300) });
}
