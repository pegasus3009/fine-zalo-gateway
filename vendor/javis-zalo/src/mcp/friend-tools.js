/**
 * Công cụ cho nick Lễ tân của dịch vụ cho thuê Trợ lý Zalo FINE (gateway v1.11.0):
 * zalo_find_user_by_phone, zalo_send_friend_request, zalo_get_self_qr.
 *
 * Chỉ nick có quyền "full" gọi được (gateway chặn ở mức read/draft vì không có trong danh sách trắng).
 * Có giới hạn nhịp trong tiến trình để tránh bị Zalo coi là tìm/kết bạn hàng loạt.
 * Không ghi số điện thoại đầy đủ vào log.
 */

import { z } from "zod";
import { getApi, isLoggedIn } from "../core/zalo-client.js";

const HOUR = 3600_000;
const DAY = 24 * HOUR;

/** Giới hạn mặc định; đổi bằng biến môi trường nếu cần. */
export const LIMITS = {
    findPerHour: Number(process.env.ZALO_FIND_PER_HOUR) || 20,
    friendPerHour: Number(process.env.ZALO_FRIEND_PER_HOUR) || 10,
    friendPerDay: Number(process.env.ZALO_FRIEND_PER_DAY) || 30,
};

/** Bộ đếm theo cửa sổ thời gian, chỉ giữ dấu thời gian, không giữ dữ liệu người dùng. */
export function createRateWindow(now = () => Date.now()) {
    const hits = new Map();
    return {
        take(key, limit, windowMs) {
            const t = now();
            const list = (hits.get(key) || []).filter((x) => t - x < windowMs);
            if (list.length >= limit) {
                hits.set(key, list);
                const retryMs = windowMs - (t - list[0]);
                return { ok: false, retryAfterSec: Math.ceil(retryMs / 1000) };
            }
            list.push(t);
            hits.set(key, list);
            return { ok: true };
        },
    };
}

/** "+84 912 345 678", "84912345678", "0912345678" → "0912345678". Trả "" nếu không phải số di động VN hợp lệ. */
export function normalizeVnPhone(input) {
    const digits = String(input || "").replace(/[\s.\-()]/g, "");
    let local = "";
    if (/^\+84\d{9,10}$/.test(digits)) local = "0" + digits.slice(3);
    else if (/^84\d{9,10}$/.test(digits)) local = "0" + digits.slice(2);
    else if (/^0\d{9,10}$/.test(digits)) local = digits;
    return /^0[1-9]\d{8,9}$/.test(local) ? local : "";
}

/** Che giữa số để ghi log: 0912345678 → 091****678. */
export function maskPhone(phone) {
    const p = String(phone || "");
    return p.length >= 7 ? `${p.slice(0, 3)}****${p.slice(-3)}` : "***";
}

const FRIEND_ERRORS = {
    225: { status: "already_friends", message: "Hai bên đã là bạn bè." },
    222: { status: "they_requested", message: "Người này đã gửi lời mời cho nick; hãy chấp nhận lời mời đó." },
    215: { status: "unreachable", message: "Người này chặn nick hoặc không nhận lời mời." },
    "-1": { status: "invalid_uid", message: "Mã Zalo không hợp lệ; hãy tìm lại theo số điện thoại." },
};

function errorCode(e) {
    if (e && (e.code || e.code === 0)) return String(e.code);
    const m = String(e?.message || "").match(/-?\d{2,4}/);
    return m ? m[0] : "";
}

/**
 * zca-js `friend_event` (type 0 = FriendEventType.ADD: hai bên vừa thành bạn bè) → một mục trong bộ đệm tin của
 * chat riêng với người đó, để FINE biết khách đã chấp nhận lời mời và bắt đầu chào, hướng dẫn (gateway v1.12.0).
 * Trả null với các loại sự kiện khác (gỡ bạn, lời mời, chặn...) và khi thiếu uid.
 */
export function friendAddedToBufferMessage(event, now = Date.now()) {
    if (!event || event.type !== 0 || event.isSelf === true) return null;
    const data = event.data;
    const uid = String(event.threadId || (typeof data === "string" ? data : data?.userId || data?.uid || data?.fromUid) || "");
    if (!/^\d{5,30}$/.test(uid)) return null;
    return {
        id: `friend:${uid}:${now}`,
        threadId: uid,
        threadType: "dm",
        senderId: uid,
        senderName: null,
        text: "[friend_added]",
        timestamp: now,
        type: "friend_added",
        attachment: null,
        replyTo: null,
        event: { kind: "friend_added", time: now },
    };
}

function ok(result) {
    return { content: [{ type: "text", text: JSON.stringify(result) }] };
}

function err(message) {
    return { content: [{ type: "text", text: `Error: ${message}` }], isError: true };
}

/**
 * @param {import("@modelcontextprotocol/sdk/server/mcp.js").McpServer} server
 * @param {{ api?: () => any, rate?: ReturnType<typeof createRateWindow>, loggedIn?: () => boolean }} [deps]
 */
// Một bộ đếm chung cho cả tiến trình: mỗi phiên MCP đăng ký lại công cụ nhưng giới hạn không được đặt lại.
const SHARED_RATE = createRateWindow();

export function registerFriendTools(server, deps = {}) {
    const api = deps.api || getApi;
    const loggedIn = deps.loggedIn || isLoggedIn;
    const rate = deps.rate || SHARED_RATE;

    server.registerTool(
        "zalo_find_user_by_phone",
        {
            title: "Find Zalo User By Phone",
            description:
                "Tìm người dùng Zalo theo số điện thoại Việt Nam. Trả uid và tên hiển thị, hoặc found=false khi số chưa có Zalo hoặc người đó tắt cho tìm bằng số điện thoại. Giới hạn số lượt mỗi giờ.",
            inputSchema: z.object({
                phone: z.string().min(9).max(20).describe("Số điện thoại, ví dụ +84912345678 hoặc 0912345678"),
            }),
        },
        async ({ phone }) => {
            const local = normalizeVnPhone(phone);
            if (!local) return err("Số điện thoại không hợp lệ.");
            if (!loggedIn()) return err("Nick chưa đăng nhập Zalo.");
            const slot = rate.take("find", LIMITS.findPerHour, HOUR);
            if (!slot.ok) return err(`Đã tới giới hạn tìm theo số trong giờ; thử lại sau ${slot.retryAfterSec} giây.`);
            try {
                const r = await api().findUser(local);
                const u = r?.uid ? r : r?.data?.uid ? r.data : null;
                if (!u) return ok({ found: false });
                return ok({
                    found: true,
                    uid: String(u.uid),
                    displayName: u.display_name || u.displayName || u.zalo_name || u.zaloName || "",
                    avatar: u.avatar || "",
                });
            } catch (e) {
                const code = errorCode(e);
                console.error(`[friend-tools] find ${maskPhone(local)} lỗi ${code || "?"}`);
                // Số chưa có Zalo hoặc bị ẩn: Zalo trả lỗi thay vì kết quả rỗng.
                if (code === "216" || code === "-1" || /not found|không tìm thấy/i.test(String(e?.message))) return ok({ found: false });
                return err("Không tìm được người dùng Zalo lúc này.");
            }
        },
    );

    server.registerTool(
        "zalo_send_friend_request",
        {
            title: "Send Zalo Friend Request",
            description:
                "Gửi lời mời kết bạn tới một uid Zalo kèm lời nhắn. Kết quả chỉ nói lời mời đã gửi hay chưa; không có nghĩa người kia đã đồng ý. Giới hạn số lời mời mỗi giờ và mỗi ngày.",
            inputSchema: z.object({
                uid: z.string().regex(/^\d{5,30}$/).describe("uid Zalo lấy từ zalo_find_user_by_phone"),
                message: z.string().max(150).default("").describe("Lời chào kèm lời mời, tối đa 150 ký tự"),
            }),
        },
        async ({ uid, message }) => {
            if (!loggedIn()) return err("Nick chưa đăng nhập Zalo.");
            const day = rate.take("friend-day", LIMITS.friendPerDay, DAY);
            if (!day.ok) return err(`Đã tới giới hạn ${LIMITS.friendPerDay} lời mời trong ngày.`);
            const hour = rate.take("friend-hour", LIMITS.friendPerHour, HOUR);
            if (!hour.ok) return err(`Đã tới giới hạn ${LIMITS.friendPerHour} lời mời trong giờ; thử lại sau ${hour.retryAfterSec} giây.`);
            try {
                await api().sendFriendRequest(message || "", uid);
                return ok({ status: "sent", uid, accepted: false, sentAt: new Date().toISOString() });
            } catch (e) {
                const known = FRIEND_ERRORS[errorCode(e)];
                if (known) return ok({ ...known, uid, accepted: known.status === "already_friends" });
                console.error(`[friend-tools] friend request lỗi ${errorCode(e) || "?"}`);
                return err("Chưa gửi được lời mời kết bạn.");
            }
        },
    );

    server.registerTool(
        "zalo_get_self_qr",
        {
            title: "Get Own Zalo QR",
            description: "Lấy link ảnh QR của chính nick này để người khác quét và kết bạn. Không trả cookie hay phiên đăng nhập.",
            inputSchema: z.object({}),
        },
        async () => {
            if (!loggedIn()) return err("Nick chưa đăng nhập Zalo.");
            try {
                const a = api();
                if (typeof a.getQR !== "function" || typeof a.getOwnId !== "function") return err("Thư viện Zalo chưa hỗ trợ lấy QR.");
                const own = String(a.getOwnId());
                const r = await a.getQR(own);
                const url = typeof r === "string" ? r : r?.[own] || r?.data?.[own] || "";
                if (!/^https:\/\//.test(url)) return err("Zalo không trả link QR.");
                return ok({ uid: own, qrUrl: url });
            } catch (e) {
                console.error(`[friend-tools] get qr lỗi ${errorCode(e) || "?"}`);
                return err("Chưa lấy được QR của nick.");
            }
        },
    );
}
