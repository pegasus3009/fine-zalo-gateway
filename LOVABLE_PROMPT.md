Thêm tính năng "Zalo Agent MCP" vào trang Kết nối (Nguồn dữ liệu & công cụ) của FINE AI. Backend Zalo đã có sẵn: một gateway HTTP trên VPS (không cần dựng thêm server). Làm gọn trong 1 lượt, không chạy kiểm tra thừa.

## 1. Secrets (Supabase Edge Function)
- ZALO_GATEWAY_URL = https://zalo.fineai.vn
- ZALO_GATEWAY_SECRET = (tôi sẽ dán) — TUYỆT ĐỐI không đưa xuống client.

## 2. Bảng
- `zalo_allowed_users (user_id uuid pk references auth.users, created_at)` — chỉ user có trong bảng này (hoặc role admin) mới thấy thẻ Zalo. RLS: user chỉ đọc dòng của mình.
- `zalo_action_log (id, user_id, connection_id, tool, args jsonb, ok bool, created_at)` — ghi mọi lần gọi tool ghi/gửi. RLS: user chỉ đọc log của mình; chỉ Edge Function ghi.

## 3. Edge Function `zalo-gateway`
- Xác thực JWT Supabase, lấy `user.id`; kiểm tra user có trong `zalo_allowed_users`, không thì 403.
- Nhận `{action, ...}` và gọi gateway với header `Authorization: Bearer ${ZALO_GATEWAY_SECRET}`, LUÔN kèm `owner=user.id` (query cho GET/DELETE, body cho POST/PATCH):
  - `start_login {label}` → POST /api/logins → `{sid}`
  - `poll_login {sid}` → GET /api/logins/:sid → `{state, qr, error, connection}`
  - `cancel_login {sid}` → DELETE /api/logins/:sid
  - `list` → GET /api/connections
  - `set_permission {id, permission: read|draft|full}` → PATCH /api/connections/:id
  - `rename {id, label}` → PATCH /api/connections/:id
  - `restart {id}` → POST /api/connections/:id/restart
  - `remove {id}` → DELETE /api/connections/:id
  - `tools {id}` → GET /api/connections/:id/tools
  - `call {id, tool, args, confirmed}` → POST /api/connections/:id/call `{tool, args}`
- Với tool gửi/ghi (`zalo_send_message`, `zalo_send_file`, `zalo_send_link`, `zalo_add_reaction`, `zalo_review_join_requests`, `zalo_mark_read`): bắt buộc `confirmed === true`, không thì trả `{needsConfirmation: true, preview}`. Ghi `zalo_action_log`.
- Trả lỗi gateway nguyên văn tiếng Việt (field `error`).

## 4. Giao diện thẻ "Zalo Agent MCP" (giống ảnh tham chiếu Javis)
- Logo Zalo, tiêu đề "Zalo Agent MCP", mô tả: "Đọc tin mới/lịch sử, tìm cuộc chat, biết ai vừa vào nhóm, duyệt người xin vào nhóm, đọc tag cuộc chat, xem media và gửi tin bằng tài khoản Zalo cá nhân."
- Danh sách chip tài khoản: chấm trạng thái (xanh = running, vàng = starting/restarting, đỏ = lỗi, tooltip lastError), tên, badge quyền màu (Toàn quyền đỏ, Ghi nháp cam, Chỉ đọc xanh dương). Bấm chip mở menu: đổi quyền (đổi lên Toàn quyền phải xác nhận lại), đổi tên, khởi động lại, xoá (xác nhận).
- Nút "+ Thêm tài khoản" mở modal "KẾT NỐI ZALO AGENT MCP":
  - Khung cảnh báo vàng: "Mặc định ở mức CHỈ ĐỌC. Muốn FINE gửi tin thay bạn, nâng lên Toàn quyền sau khi kết nối. Kết nối dùng API Zalo không chính thức (zca-js): tài khoản CÓ THỂ bị hạn chế hoặc KHOÁ; nên dùng tài khoản phụ và không gửi hàng loạt."
  - Khung xanh: "Bấm nút, mở app Zalo trên điện thoại → Quét mã QR → quét mã bên dưới. Mã sống 3 phút."
  - Ô "Tên gợi nhớ (tuỳ chọn)", nút cam "Tôi hiểu rủi ro, hiện mã QR", nút "Đóng".
  - Sau khi bấm: gọi start_login, rồi poll_login mỗi 2 giây; state `qr` → hiện ảnh QR (dataUrl) cỡ lớn, có đồng hồ đếm ngược 3:00; `done` → "Đã kết nối <tên>" và làm mới danh sách; `error` → hiện lỗi + nút "Tạo mã mới". Đóng modal giữa chừng thì gọi cancel_login. Dừng poll khi rời trang.
- Responsive tốt trên điện thoại (ảnh tham chiếu là màn hình mobile).

## 5. Cho trợ lý FINE dùng Zalo trong chat
- Thêm các tool cho agent chat (gọi qua Edge Function `call`): `zalo_search_threads`, `zalo_list_threads`, `zalo_get_messages`, `zalo_get_history`, `zalo_search_history`, `zalo_send_message`.
- Nhiều tài khoản: hỏi lại dùng tài khoản nào nếu không rõ. Tìm cuộc chat trùng tên: hỏi lại, không đoán.
- Gửi tin: KHÔNG gửi ngay. Hiện thẻ xác nhận trong chat (tài khoản, người/nhóm nhận, nội dung) với nút "Gửi" / "Huỷ"; chỉ khi user bấm Gửi mới gọi với `confirmed: true`. Tin Zalo không thu hồi được.
