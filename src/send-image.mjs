function httpError(status, message) { const e = new Error(message); e.status = status; return e; }
const IMAGE_TYPES = { "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif" };
const MAX_IMAGE = 12 * 1024 * 1024;
function sniffImage(buf) {
    if (buf.length > 8 && buf[0] === 0x89 && buf[1] === 0x50) return "image/png";
    if (buf.length > 3 && buf[0] === 0xff && buf[1] === 0xd8) return "image/jpeg";
    if (buf.length > 12 && buf.toString("ascii", 0, 4) === "RIFF" && buf.toString("ascii", 8, 12) === "WEBP") return "image/webp";
    if (buf.length > 6 && buf.toString("ascii", 0, 3) === "GIF") return "image/gif";
    return null;
}
export async function loadImage(b, fetchImpl = fetch) {
    let buf;
    if (b.contentBase64) buf = Buffer.from(String(b.contentBase64).replace(/^data:[^,]*,/, ""), "base64");
    else if (b.url) {
        let u; try { u = new URL(String(b.url)); } catch { throw httpError(400, "url không hợp lệ"); }
        if (u.protocol !== "https:") throw httpError(400, "Chỉ nhận url https");
        const r = await fetchImpl(u, { redirect: "follow", signal: AbortSignal.timeout(20000) });
        if (!r.ok) throw httpError(502, `Không tải được ảnh (${r.status})`);
        const len = Number(r.headers.get("content-length") || 0);
        if (len > MAX_IMAGE) throw httpError(413, "Ảnh quá lớn (tối đa 12MB)");
        buf = Buffer.from(await r.arrayBuffer());
    } else throw httpError(400, "Thiếu contentBase64 hoặc url");
    if (!buf.length) throw httpError(400, "Ảnh rỗng");
    if (buf.length > MAX_IMAGE) throw httpError(413, "Ảnh quá lớn (tối đa 12MB)");
    const type = sniffImage(buf);
    if (!type) throw httpError(415, "Chỉ gửi được ảnh PNG, JPEG, WEBP hoặc GIF");
    return { buf, type, ext: IMAGE_TYPES[type] };
}

// Gửi tệp kết quả (docx/pptx/xlsx/pdf…) do FINE tạo vào Zalo.
export const FILE_EXTS = new Set(["pdf", "docx", "doc", "xlsx", "xls", "pptx", "ppt", "csv", "txt", "md", "png", "jpg", "jpeg", "webp", "gif", "zip"]);
export const MAX_FILE = 25 * 1024 * 1024;
export function safeFileName(name) {
    const raw = String(name || "").normalize("NFC").replace(/[\\/:*?"<>|\u0000-\u001f]+/g, "-").replace(/\s+/g, " ").trim().slice(0, 120);
    const m = /\.([a-z0-9]{1,5})$/i.exec(raw);
    const ext = m ? m[1].toLowerCase() : "";
    if (!ext || !FILE_EXTS.has(ext)) throw httpError(415, `Loại tệp không được phép (${ext || "không có đuôi"})`);
    const base = raw.slice(0, raw.length - ext.length - 1).replace(/^\.+/, "") || "fine-file";
    return { base, ext };
}
export async function loadFile(b, fetchImpl = fetch) {
    const { base, ext } = safeFileName(b.fileName);
    let buf;
    if (b.contentBase64) buf = Buffer.from(String(b.contentBase64).replace(/^data:[^,]*,/, ""), "base64");
    else if (b.url) {
        let u; try { u = new URL(String(b.url)); } catch { throw httpError(400, "url không hợp lệ"); }
        if (u.protocol !== "https:") throw httpError(400, "Chỉ nhận url https");
        const r = await fetchImpl(u, { redirect: "follow", signal: AbortSignal.timeout(30000) });
        if (!r.ok) throw httpError(502, `Không tải được tệp (${r.status})`);
        if (Number(r.headers.get("content-length") || 0) > MAX_FILE) throw httpError(413, "Tệp quá lớn (tối đa 25MB)");
        buf = Buffer.from(await r.arrayBuffer());
    } else throw httpError(400, "Thiếu contentBase64 hoặc url");
    if (!buf.length) throw httpError(400, "Tệp rỗng");
    if (buf.length > MAX_FILE) throw httpError(413, "Tệp quá lớn (tối đa 25MB)");
    return { buf, base, ext };
}
