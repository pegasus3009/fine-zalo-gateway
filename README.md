# FINE Zalo Gateway

Gateway giúp FINE AI kết nối **Zalo cá nhân** bằng QR ngay trên giao diện (giống thẻ "Zalo Agent MCP" của Javis OS), không cần gõ lệnh trên VPS.

Bên dưới chạy [`javis-zalo`](https://github.com/blogminhquy/javis-zalo) v1.14.0 (MIT), dùng API Zalo **không chính thức** (zca-js).
> ⚠️ Tài khoản Zalo có thể bị hạn chế hoặc khoá. Nên dùng nick phụ, không gửi tự động hàng loạt.

```
FINE AI (Lovable) ──► Supabase Edge Function "zalo-gateway" ──HTTPS + GATEWAY_SECRET──► Gateway (VPS)
Claude / MCP client ──HTTPS + token riêng từng kết nối──► /mcp/<id> ─┘      └─► javis-zalo mcp (mỗi nick 1 tiến trình)
```






## v1.16.2: đọc tiếp tệp dài khi FineAI gửi lại

- FineAI hết 200 giây chờ một tệp dài thì gửi lại đúng tin đó. Trước đây gateway thấy lượt cũ đã quá hạn là báo "Tác vụ file bị ngắt…", dù bộ đọc đã lưu tiến độ. Giờ gateway tìm tác vụ đọc cũ của cùng tệp: đã xong thì trả kết quả, đang dở thì đọc tiếp từ phần đã lưu (chờ tối đa 120 giây), không tải lại tệp. Không có tác vụ cũ hoặc tác vụ đã lỗi thì giữ thông báo cũ. Vì: 7 tệp lỗi "bị ngắt" từ 11 tới 17/12.
- CI chạy cả bộ test vitest (`npm test`), trước đây bị bỏ sót.

## v1.16.1: giải nén RAR, 7z, TAR như ZIP

- Lệnh "lưu"/"lưu và giải nén" với tệp `.rar` (RAR4, RAR5), `.7z`, `.tar`, `.tar.gz`/`.tgz` được giải thành từng tệp con như ZIP. Vì: thử thật ngày 14/12 với tệp RAR 96 MB chỉ cất bản gốc rồi báo "Đã lưu 0 tệp".
- Cùng quy tắc an toàn với ZIP: chặn đường dẫn `..`/tuyệt đối, liên kết, thiết bị; tệp có mật khẩu bị từ chối; tối đa 300 MB giải nén, 500 tệp, tỷ lệ nén 100 lần (RAR/7z tính trên cả gói); gói lồng nhau (zip/rar/7z/tar trong gói) chỉ giải 1 tầng; tệp con lỗi chỉ làm hỏng dòng của nó; dấu MẬT vẫn chặn cả gói; "không giải nén" cất nguyên gói như một bản gốc.
- Gói hỏng hoặc định dạng lạ: "Không giải nén được tệp nén này; nếu tệp có mật khẩu, anh/chị gửi bản không mật khẩu giúp em."
- Ảnh `fine-zalo-files` cài thêm `libarchive13`; chỉ bật đúng định dạng RAR/RAR5/7z/TAR nhận ra theo byte đầu (không bật mọi định dạng của libarchive).

## v1.16.0: tệp lớn tới 100 MB, giữ bản gốc trên VPS

- Chủ nick gửi một tệp (kể cả ZIP) kèm lệnh "lưu": gateway tải tệp theo luồng xuống volume `fine-originals`, container mới `zalo-ingest-worker` (không mạng ra ngoài, cổng 8092 chỉ trong mạng `files-internal`) giải nén, cất bản gốc theo SHA-256 và đọc chữ; gateway đẩy bản kê và chữ sang FINE.
- Giới hạn mới: tệp đính kèm tối đa 100 MB; ZIP giải nén tối đa 300 MB và 500 tệp, ZIP lồng nhau chỉ giải 1 tầng, tỷ lệ nén tối đa 100; ZIP mã hóa và tệp chạy được bị từ chối; hạn tải 300 giây; mỗi yêu cầu gateway sang FINE dưới 8 MB (chữ chia phần 500.000 ký tự).
- Nơi lưu bản gốc: volume Docker `fine-originals`, gắn tại `/originals` ở cả `zalo-gateway` và `zalo-ingest-worker`. Hạn mức mỗi chủ nick `ORIGINALS_QUOTA_PER_OWNER` (mặc định 5 GB); dưới `ORIGINALS_MIN_FREE` (mặc định 5 GB) đĩa trống thì không giữ thêm bản gốc.
- **Volume `fine-originals` cần snapshot Hostinger định kỳ.** Đây là nơi duy nhất giữ bản gốc; mất volume là mất bản gốc (chữ đã vào Kho FINE vẫn còn).
- Link tải bản gốc `/o/<token>`: ký HMAC, hạn 10 phút, dùng một lần, gắn với `sha256` và chủ sở hữu.
- API của worker (trừ `/health`) chỉ nhận lời gọi có tiêu đề `x-worker-auth` = HMAC-SHA256(`ORIGINALS_SECRET`, "worker-api"); gateway tự gửi. Container khác trong `files-internal` (như bộ đọc tệp) không gọi được `/originals/release` hay `/ingest/start`.
- Quyền thư mục: gateway chạy user `node` (uid 1000), không root và không cần capability nào. Worker chạy cùng uid 1000 (đặt umask 077, tệp 0600) nên hai bên đọc ghi được tệp của nhau; service `fine-originals-init` chỉnh quyền volume một lần.
- Biến môi trường:
  - `ORIGINALS_SECRET` (bắt buộc, ít nhất 32 ký tự ngẫu nhiên; dùng chung cho gateway và worker để tạo khoá chủ sở hữu, ký link và xác thực lời gọi gateway → worker). Thiếu hoặc để trống thì compose không chạy (`.env.example` cố ý để trống).
  - **Tạo `ORIGINALS_SECRET` một lần** (`openssl rand -hex 32`), **lưu bản sao an toàn** cùng snapshot volume, và **không bao giờ đổi**: tên thư mục và khóa tra cứu bản gốc của từng chủ nick tính từ khóa này, đổi khóa là mất đường tới mọi bản gốc đã lưu.
  - `ORIGINALS_QUOTA_PER_OWNER=5368709120`, `ORIGINALS_MIN_FREE=5368709120` (tùy chọn).
  - `FINE_INGEST_URL` (tùy chọn; để trống thì suy ra từ `FINE_WEBHOOK_URL`).
  - Đặt trong phần biến môi trường của Docker Manager cùng `DOMAIN` và `GATEWAY_SECRET`, hoặc theo mẫu `.env.example`.
- Chạy kiểm thử: `node --test test/*.test.mjs` (dạng thư mục `node --test test/` lỗi trên Node 22) và `cd fine-zalo-files && python3 -m unittest`.

## v1.15.1: nhận thêm máy chủ tệp của Zalo

- Bộ đọc tệp nhận thêm các máy chủ tệp đánh số khác của Zalo trên đúng ba tên miền `dlfl.vn`, `flchat.vn`, `dlmd.me` (ví dụ `do37.dlfl.vn`, `fg40.dlfl.vn`, `video-stal-44.dlmd.me`), không chỉ `file-stal-N`. Vì: từ 06/12 đến 12/12 có 8 tệp bị từ chối với lỗi "Máy chủ tệp lạ" ở các máy chủ này.
- Không mở cả tên miền: tên miền gốc và tên phụ dạng chữ (www, api…) vẫn bị chặn; vẫn chỉ HTTPS, kiểm tra IP công khai, ghim IP, kiểm tra lại từng bước chuyển hướng và giữ giới hạn dung lượng, thời gian.

## v1.15.0: trả lời trích dẫn một ảnh thì tải lại ảnh đó

- Tin trả lời có trích dẫn một ẢNH (kể cả ảnh do chính Bot gửi) được gateway tải lại ảnh từ link trích dẫn và gửi sang FINE như ảnh của tin trả lời: tên `anh-trich-dan.jpg`, kèm `quoted: true`, `quotedMsgId` và `quotedCaption` (chú thích ảnh nếu có). Vì: hỏi "cô bán phở là ai?" khi trích dẫn ảnh thì AI phải nhìn được ảnh, không trả lời "chưa lấy lại được tệp".
- Link trích dẫn chỉ tải từ máy chủ Zalo đã cho phép; link trang web thường (share.link) không bị coi là ảnh.

## v1.14.0: trả lời trích dẫn một tệp thì đọc lại tệp đó

- Tin trả lời có trích dẫn (quote) một TỆP, dù chữ chỉ là "." hay bất kỳ gì, được gateway đọc lại tệp từ link của trích dẫn (`quote.attach` của Zalo) rồi gửi sang FINE như tệp của chính tin trả lời, kèm `quoted: true` và `quotedMsgId`. Vì: tệp từng lỗi (giới hạn cũ, bộ đọc bận) cần đọc lại mà không bắt gửi lại.
- Link trích dẫn đã hết hạn thì trả lỗi tệp bình thường ("CDN không cho tải file hoặc URL đã hết hạn") để FINE xin gửi lại.
- Ảnh trích dẫn không tải lại. Link ký của tệp trích dẫn không bao giờ gửi sang FINE; `replyTo.attachment` chỉ còn tên và loại.
- javis-zalo: `replyTo.attachment` {type, url, description} lấy từ `quote.attach`.

## v1.13.1: lỗi link Google Drive hiện đúng lý do

- `/fetch-link` luôn trả `fileName` ("Tệp Google Drive" khi chưa tải được) và `mimeType` kể cả khi lỗi, để FINE hiện nguyên văn lý do (link riêng tư, vượt 30 MiB…) thay vì câu chung "Gateway chưa trả thông tin tệp". Lỗi được ghi một dòng vào log gateway (không kèm link).

## v1.13.0: tài liệu 30 MB, PDF 400 trang, đọc link Google Drive công khai

- Tài liệu chữ (PDF, Word, Excel, PowerPoint, OpenDocument, RTF, tệp chữ) nhận tới 30 MiB; ảnh, âm thanh, ZIP và tệp trong ZIP giữ 10 MiB. Tệp trên 10 MiB chỉ gửi chữ đã đọc sang FINE (không kèm bản gốc, đánh dấu `originalOmitted: true`, có `sizeBytes`) để tin đẩy không vượt 15 MB.
- PDF tới 400 trang. Chữ của cả tệp lấy bằng một lần pdftotext (350 trang khoảng 0,3 giây); chỉ trang ảnh scan mới OCR, tối đa 80 trang scan; vượt thì báo rõ số trang scan.
- Tác vụ đọc dài hết lượt 120 giây thì gateway tự đọc tiếp (tối đa 3 lần) và bộ đọc tự chạy nốt tác vụ "paused" trong nền.
- Endpoint mới `POST /api/connections/:id/fetch-link` nhận `{msgId, threadId, url, includeContent?}` cho link `https://drive.google.com/file/d/…`, `open?id=`, `uc?id=` và Google Docs/Sheets/Slides (xuất DOCX/XLSX/PPTX). Chỉ đi tới máy chủ Google cố định (drive/docs/drive.usercontent.google.com, *.googleusercontent.com), HTTPS, IP ghim, không cookie. Link riêng tư hoặc thư mục báo lỗi rõ. Trả cùng dạng `/files`, thêm `source: "google-drive"`.
- Lỗi đường tải nêu tên máy chủ bị từ chối (từ v1.12.2).

## v1.12.2: báo rõ máy chủ tệp bị từ chối

- Khi đường tải tệp Zalo bị từ chối, lỗi nay nêu lý do và tên máy chủ (không kèm đường dẫn hay tham số): "Máy chủ tệp lạ, chưa nằm trong danh sách Zalo cho phép (máy chủ: …)", "giao thức: http", hoặc "trỏ vào mạng nội bộ". Vì: một PDF lớn ngày 06/12 bị từ chối mà không biết Zalo dùng máy chủ nào.
- Danh sách máy chủ cho phép giữ nguyên; thêm máy chủ mới chỉ sau khi xem tên thật.

## v1.12.1: ZIP nhiều tệp (lịch tuần cả năm)

- Một ZIP đính kèm nay nhận tới 100 tệp (trước 20), không tính thư mục; tổng giải nén 50 MiB (trước 20 MiB); tổng chữ đọc được 1.000.000 ký tự (trước 500.000). Vì: một năm lịch làm việc tuần là khoảng 50 tệp.
- Vượt giới hạn thì báo rõ số tệp: "ZIP có N tệp, vượt giới hạn 100 tệp; anh/chị chia thành nhiều ZIP nhỏ hơn giúp em."
- Các chặn an toàn giữ nguyên: không ZIP lồng, không tệp chạy được, không đường dẫn lạ, tỷ lệ nén tối đa 100, mỗi tệp 10 MiB, dấu MẬT chặn cả gói.

## v1.12.0: báo FineAI khi khách chấp nhận kết bạn

- Khi một người chấp nhận lời mời kết bạn của nick (sự kiện `friend_event` loại thêm bạn của zca-js), bộ đệm tin có thêm một mục trong chat riêng với người đó: `type: "friend_added"`, `text: "[friend_added]"`, `event.kind: "friend_added"`. Mục này đi theo đường đẩy tin sang FineAI như mọi tin khác, để FineAI chào và hướng dẫn khách mới ngay, không phải chờ khách nhắn trước.
- Các loại sự kiện bạn bè khác (gỡ bạn, chặn, lời mời mới) không được đẩy.

## v1.11.0: công cụ cho nick Lễ tân (cho thuê Trợ lý Zalo FINE)

- `zalo_find_user_by_phone {phone}`: tìm Zalo theo số di động Việt Nam (+84…, 84…, 0…). Trả `{found:true, uid, displayName, avatar}` hoặc `{found:false}` khi số chưa có Zalo hoặc người đó tắt cho tìm bằng số. Tối đa 20 lượt/giờ/nick (`ZALO_FIND_PER_HOUR`).
- `zalo_send_friend_request {uid, message}`: gửi lời mời kết bạn, trả `status` (`sent`, `already_friends`, `they_requested`, `unreachable`, `invalid_uid`) và `accepted:false` khi mới gửi, không coi là đã đồng ý. Tối đa 10 lời mời/giờ và 30/ngày/nick (`ZALO_FRIEND_PER_HOUR`, `ZALO_FRIEND_PER_DAY`).
- `zalo_get_self_qr {}`: link ảnh QR của chính nick để khách tự quét kết bạn khi số bị ẩn. Không trả cookie hay phiên đăng nhập.
- Ba công cụ chỉ chạy với nick quyền **Toàn quyền**; nick quyền Chỉ đọc/Ghi nháp bị chặn như mọi công cụ ngoài danh sách trắng. Log chỉ ghi số đã che giữa.
- Chỉ dùng cho nick Lễ tân, không dùng nick cá nhân của Chủ.

## v1.10.1: /health báo đúng phiên bản

- Số phiên bản trên `/health` đọc từ `package.json`. Từ v1.9.4 tới v1.10.0 trang này vẫn ghi cứng "1.9.3" dù ảnh mới đã chạy.

## v1.10.0: đọc mọi loại tệp như Zalo Javis

- Đọc thêm JSON, TSV, LOG, YAML, XML, HTML (bỏ script/style), RTF, ODT/ODS/ODP (qua LibreOffice), ảnh GIF, BMP, TIFF (OCR khung đầu).
- Tệp không đuôi hoặc đuôi lạ được nhận diện theo byte đầu (PDF, ảnh, Word/Excel/PowerPoint, ZIP, RTF, âm thanh, chữ thường).
- Tệp chưa trích được chữ (âm thanh, video, RAR/7Z/GZ/TAR, loại lạ) không còn báo lỗi: trả `processingState: "unsupported"`, `fileKind` (audio/video/archive/other) và lời nói thật cho người dùng. Âm thanh kèm nguyên tệp (tối đa 10 MiB) để FineAI tự chuyển giọng nói thành chữ.
- Tệp chạy được (exe, bat, js, apk...) bị từ chối, kể cả trong ZIP.
- ZIP có tệp con chưa đọc được vẫn đọc các tệp còn lại; tệp con bỏ qua được đánh dấu `skipped` và `reason` trong `members`. Dấu MẬT vẫn chặn cả gói.
- Tải tệp từ Zalo: máy chủ trả 202 hoặc 200 rỗng (tệp chưa sẵn sàng) thì tự hỏi lại sau 0,8 / 1,5 / 2,5 / 4 giây, trong 45 giây.

## v1.9.4: danh sách tệp trong ZIP

- Tệp ZIP gửi qua Zalo nay kèm `archive: true` và `members` (tên, dung lượng, số ký tự đọc được của từng tệp) để FineAI hỏi "Giải nén / Giải nén và Lưu" trước khi xử lý tiếp. Không đổi giới hạn an toàn ZIP (20 tệp, 20 MiB giải nén, không ZIP lồng).

## v1.9.3: phản hồi Zalo nhanh hơn

- Gateway đọc tin mới từ bộ đệm nội bộ mỗi 1 giây (trước 3 giây), lệnh và menu tới FineAI sớm hơn khoảng 2 giây. Vẫn đổi được bằng `PUSH_INTERVAL_MS`.

## v1.9.2: sửa lỗi "Yêu cầu tác vụ tệp không hợp lệ" với .doc/.docx/.pdf

- Nguyên nhân: volume `zalo-file-jobs` được tạo khi ảnh bộ đọc còn cũ nên thư mục `/jobs` thuộc root, bộ đọc (UID 65534) không ghi được, mọi tệp Word/PDF gửi qua Zalo đều lỗi.
- Compose thêm bước `zalo-file-jobs-init` chạy 1 lần, chỉnh quyền `/jobs` rồi thoát (không mạng, không đụng `zalo-data`).
- Bộ đọc báo rõ 503 khi `/jobs` không ghi được; gateway khi đó tự dùng bộ đọc cũ, tệp vẫn được đọc.

## v1.9.1: healthcheck bộ đọc tệp

- Bộ đọc có `GET /health`: báo 503 khi thư mục tiến độ `/jobs` không ghi được. Compose kiểm tra mỗi 30 giây, Docker hiện trạng thái healthy/unhealthy.
- Sửa test tên ảnh Zalo theo hành vi hiện tại.

## v1.9.0: tiến độ tệp bền vững (native file jobs) cho FineAI

- Bộ đọc thêm tác vụ tệp lưu tiến độ từng trang/phần (`file_jobs.py`, `native_processor.py`): PDF (kể cả scan OCR), DOC/DOCX, PPTX, ZIP, TXT/MD. Ngắt giữa chừng thì Tiếp tục từ phần chưa xong, Thử lại phần lỗi, Đọc lại từ đầu (cần xác nhận), xuất Markdown/DOCX/PDF.
- Gateway thêm API `/connections/:id/file-jobs` (bắt buộc đúng chủ) cho trang Tiến độ tệp trên FineAI.
- Excel (.xlsx) vẫn đi bộ đọc cũ có lọc chữ v1.8.6; tác vụ tệp tải lên từ FineAI cũng dùng đúng bộ lọc đó.
- Compose thêm volume riêng `zalo-file-jobs:/jobs` và `FINE_FILE_JOB_DIR=/jobs` cho bộ đọc. Giữ nguyên `zalo-data`, tên project, secret.
- Cập nhật VPS: `git pull && docker compose up -d` (ảnh mới do GitHub Actions build). Tuyệt đối không `docker compose down -v`.

## v1.8.6: Excel dài chỉ lấy chữ, không từ chối

- Bộ đọc XLSX chỉ lấy chữ: bỏ định dạng, ô và cột trống toàn sheet, sheet ẩn, số thực dài (0.30000000000000004 thành 0.3), gộp dòng lặp liên tiếp.
- Sau khi lọc vẫn vượt 500.000 ký tự: giữ phần đầu (tiêu đề) và phần cuối mỗi sheet theo tỷ lệ, chèn dòng "[... đã lược N dòng ở giữa ...]" và ghi chú đầu tệp nói rõ sheet nào lược bao nhiêu dòng. Không còn báo lỗi "Bảng tính vượt 500.000 ký tự".
- Chỉ từ chối khi chữ thô vượt 4 triệu ký tự (gợi ý tách sheet).
- Cập nhật VPS: `git pull && docker compose up -d --build`.

## v1.8.5 — không trích dẫn tin hệ thống, lỗi công cụ không làm nick "đỏ"

- `zalo_send_message` với `replyToMsgId` là tin hệ thống (join:/leave:… không có cliMsgId) → bỏ trích dẫn, gửi thường; trích dẫn lỗi → thử lại một lần không trích dẫn (`unquoted: true`).
- Dòng lỗi `[mcp-tools]` (một lần gọi công cụ) ghi vào `lastToolError` (tự hết sau 10 phút), không còn ghi đè `lastError` của tiến trình MCP.

## v1.8.4 — chuyển đúng loại việc cho FINE (chat sâu chạy nền)

`POST /tasks` trước đây bỏ các trường `chatDeep`, `taskId`, `reconcileOnly`, nên mọi lượt đánh thức đều chạy hàng sản phẩm và câu trả lời sâu
(bot đã nhắn "Em đang tra/soạn…") nằm chờ mãi. Từ 1.8.4 gateway giữ các trường này, chống trùng theo từng loại việc,
và lượt trùng đến lúc đang chạy được chạy thêm một lần sau khi xong.

## v1.8.3 — /health cho FINE có id và giờ đẩy tin từng nick

Gọi `/health` kèm `Authorization: Bearer GATEWAY_SECRET` thì mỗi mục `mcp[]` có thêm `id` và `push {lastPushAt, cursor, error}`,
để FINE ghép trạng thái nghe tin và phát hiện "realtime chậm" theo từng nick. Không kèm secret thì vẫn là bản công khai, không lộ id.

## v1.8.2 — đi đường IPv6 khi IPv4 của VPS không ra được Zalo

Trên VPS, `curl -4 https://wpa.chat.zalo.me` có lúc timeout trong khi `curl -6` vẫn được. MCP khi đó báo "Not logged in" (lỗi mạng `fetch failed`).
- docker-compose thêm mạng `egress6` (bật IPv6) cho `zalo-gateway`.
- Container có IPv6 thì ưu tiên IPv6 và thử song song hai đường (happy eyeballs, 1,5 giây mỗi đường), áp dụng cho cả tiến trình javis-zalo.
- `GET /net-check`: thử kết nối máy chủ Zalo qua IPv4 và IPv6 từ trong container (kết quả giữ 60 giây).

## v1.8.1 — sửa đẩy tin kẹt sau khi MCP chạy lại

Bộ đệm tin nằm trong tiến trình MCP. Khi MCP chạy lại (đăng nhập lại, crash, watchdog), con trỏ bộ đệm đánh số lại từ 1,
nhưng vòng đẩy tin vẫn đọc từ con trỏ cũ nên không thấy tin mới: FINE chỉ còn nhận qua kéo 1 phút/lần (trễ 10–90 giây).
Từ 1.8.1 con trỏ gắn với lần khởi động MCP; khởi động lại thì đọc lại từ đầu (chống trùng theo msgId).
`/health` → `push.cursor`, `push.cursorResets`, `push.mcpStartedAt`.

## Cài trên Hostinger (không dùng Terminal)

1. **Trỏ tên miền**: ở DNS của fineai.vn, tạo bản ghi `A`, tên `zalo`, giá trị = IP VPS.
2. **Tạo khoá bí mật**: một chuỗi ngẫu nhiên ≥ 32 ký tự (trình quản lý mật khẩu tạo giúp). Giữ kín.
3. hPanel → VPS → **Docker Manager** → **Compose** → **Compose from URL** → dán link repo GitHub này.
4. Ở phần biến môi trường, điền `DOMAIN=zalo.fineai.vn` và `GATEWAY_SECRET=<khoá ở bước 2>` → **Deploy**.
5. Mở `https://zalo.fineai.vn/health` thấy `{"ok":true,...}` là xong. HTTPS do Caddy tự cấp.

> Nếu VPS đã có ứng dụng khác chiếm cổng 80/443 (Traefik, Nginx Proxy Manager…), xoá service `caddy` và
> trỏ proxy sẵn có vào `zalo-gateway:8080`.

Cập nhật: trong Docker Manager bấm **Redeploy** (kéo mã mới, phiên Zalo nằm trong volume `zalo-data` nên không phải quét lại).

## Phân quyền

| Mức | Tool được dùng |
|---|---|
| `read` – Chỉ đọc (**mặc định**) | get_messages, get_history, search_history, list_threads, search_threads, view_media, get_group_joins, list_join_requests, get_labels |
| `draft` – Ghi nháp | thêm `zalo_mark_read` |
| `full` – Toàn quyền | mọi tool, kể cả gửi tin, gửi file, duyệt người vào nhóm |

Tool mới chưa có trong danh sách bị chặn ở mức read/draft.

## API (Edge Function gọi, header `Authorization: Bearer <GATEWAY_SECRET>`)

Mọi request nên kèm `owner=<supabase user id>` (query hoặc body) để mỗi người chỉ thấy kết nối của mình.

| Method | Đường dẫn | Ý nghĩa |
|---|---|---|
| POST | `/api/logins` `{label, owner, permission?}` | Bắt đầu đăng nhập → `{sid}`. Cùng owner quét lại đúng nick đã có (hoặc đã xoá) → **dùng lại id cũ** |
| POST | `/api/connections/:id/relogin` | Kết nối lại (quét QR mới) cho kết nối đã có, giữ nguyên id; quét nhầm nick khác thì báo lỗi |
| GET | `/api/logins/:sid` | `{state: starting/qr/done/error, qr (dataUrl), error, connection}` — hỏi lại mỗi 2 giây |
| DELETE | `/api/logins/:sid` | Huỷ |
| GET | `/api/connections` | Danh sách kết nối `{id,label,name,ownId,permission,status,lastError}` |
| PATCH | `/api/connections/:id` `{permission?, label?}` | Đổi quyền / tên |
| POST | `/api/connections/:id/restart` | Khởi động lại tiến trình MCP |
| DELETE | `/api/connections/:id` | Xoá kết nối + phiên |
| GET | `/api/connections/:id/tools` | Tool được phép |
| POST | `/api/connections/:id/call` `{tool, args}` | Gọi tool → kết quả MCP |
| GET | `/api/connections/:id/mcp-credentials` | `{path, token}` để thêm vào Claude |
| POST | `/api/connections/:id/rotate-token` | Đổi token MCP |

## Đẩy tin mới sang FINE (webhook)

Đặt `FINE_WEBHOOK_URL` và `FINE_WEBHOOK_SECRET` (≥ 32 ký tự, khác GATEWAY_SECRET). Mỗi `PUSH_INTERVAL_MS`
(mặc định 3 giây) gateway gom tin mới của từng nick và `POST` sang FINE:

```json
{ "type": "zalo.messages", "connectionId": "z_…", "owner": "<supabase user id>", "label": "Fine",
  "ownId": "…", "messages": [ { "msgId": "…", "threadId": "…", "threadType": 0, "isSelf": false, "text": "…", … } ],
  "sync": { "complete": true } }
```

Header `x-fine-timestamp` (giây) và `x-fine-signature: sha256=HMAC_SHA256(secret, "<timestamp>.<body>")`.
FINE phải kiểm chữ ký, từ chối timestamp lệch > 5 phút, trả 2xx nhanh và **chống trùng theo `msgId`**
(gửi hỏng sẽ được gửi lại). Tắt/bật theo từng nick: `PATCH /api/connections/:id {"push": false}`.
Tin có `isSelf: true` là tin chính chủ nick gửi (bằng tay hoặc bot) — không được trả lời.

## Dùng với Claude

Claude → Settings → Connectors → **Add custom connector**: URL `https://zalo.fineai.vn/mcp/<id>`,
header `Authorization: Bearer <token>` (lấy từ `mcp-credentials`). Gateway trả JSON (Streamable HTTP, stateless).

## Lỗi thường gặp

- **QR hết hạn**: QR sống 3 phút; bấm Kết nối lại.
- **"Nick đã kết nối sẵn"**: Zalo chỉ giữ 1 kết nối Web mỗi nick; hai kết nối cùng nick sẽ đá nhau.
- **status `restarting`, lastError "phiên đang dùng nơi khác"**: đóng Zalo Web / Javis / tiến trình khác đang dùng cùng nick, rồi bấm Khởi động lại.
- Lịch sử chỉ có từ lúc kết nối, cộng khoảng 2 tuần tin Zalo gửi lại khi nối.


### Gửi ảnh vào Zalo (v1.5.0)
`POST /api/connections/:id/send-image` (Bearer GATEWAY_SECRET, có `x-fine-owner` nếu dùng phạm vi chủ)
Body: `{ "threadId": "...", "threadType": 0|1, "contentBase64": "<base64 hoặc data URL>" | "url": "https://...", "caption": "...", "fileName": "ten-anh" }`
- Chỉ PNG/JPEG/WEBP/GIF (kiểm tra nội dung thật), tối đa 12MB, url phải https.
- Ghi tạm vào outbox riêng của tài khoản rồi gọi `zalo_send_file` (vẫn theo quyền của kết nối: cần Toàn quyền), xoá tệp sau 60 giây.

### Gửi tệp kết quả vào Zalo (v1.6.0)
`POST /api/connections/:id/send-file` — body `{ threadId, threadType, fileName: "Slide giao ban.pptx", contentBase64 | url (https), caption }`.
Cho phép pdf, docx/doc, xlsx/xls, pptx/ppt, csv, txt, md, ảnh, zip; tối đa 25MB. Ghi tạm vào outbox riêng của tài khoản, gọi `zalo_send_file` (cần Toàn quyền), xoá sau 2 phút.

### Bộ chạy nhiệm vụ sản phẩm của FINE (v1.7.0)
`POST /tasks` (Bearer GATEWAY_SECRET, body `{owner, connectionId}`) → 202 ngay; gateway giữ kết nối tới `FINE_TASK_URL` (mặc định suy từ `FINE_WEBHOOK_URL`: `/api/public/jobs/fine-zalo-task`, ký HMAC như webhook) cho tới khi FINE tạo xong ảnh/slide/tài liệu. Tối đa 2 chạy, 20 chờ, mỗi nick 1 kết nối. Trạng thái xem ở `/health` → `tasks`.
Trong FINE đặt `ZALO_TASK_WORKER_URL=https://zalo.fineai.vn` — không cần container hay cấu hình Caddy riêng.
