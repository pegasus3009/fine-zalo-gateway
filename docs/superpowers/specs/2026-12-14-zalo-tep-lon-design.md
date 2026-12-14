# Bot Zalo FINE AI: tệp lớn, giải nén ZIP, lưu bản gốc trên VPS, phân loại theo yêu cầu

Ngày: 2026-12-14. Phạm vi: repo `fine-zalo-gateway` (gateway + bộ xử lý tệp trên VPS 2088577) và repo `fine-ai` (FINE AI, đồng bộ với Lovable).

## 1. Mục đích và lý do

Chủ nick gửi tệp cho bot Fineai trên Zalo kèm yêu cầu, ví dụ "lưu @Fineai, nếu file zip thì lưu và giải nén". Ngày 14/12, bot từ chối `2110161.zip` (14,24 MB) với lỗi "File vượt 10 MiB", trong khi Fine bên Javis xử lý được cùng tệp đó: lưu ZIP gốc, giải nén, báo không trùng.

Bot Fineai phải làm được việc tương tự:
- nhận tệp lớn;
- tự giải nén ZIP;
- giữ tệp gốc để tải lại;
- đọc chữ để tra cứu và phân tích;
- xếp vào kho FINE theo thư mục hoặc cách phân loại người gửi nói trong tin.

Đối tượng dùng là cán bộ cấp xã/phường. Họ cần tải lại đúng văn bản đã ký, nên phải giữ bản gốc.

## 2. Hiện trạng (đã kiểm tra trong mã)

- **Giới hạn 10 MiB cho ZIP và tệp trong ZIP nằm ở nhiều tầng:**
  - `processor.py`: `MAX_FILE` 10 MiB, `MAX_DOC` 30 MiB, `MAX_TOTAL` 50 MiB, `MAX_FILES` 100, không cho ZIP lồng;
  - `gateway-files.mjs`: `MAX_OUTPUT` 45 MB;
  - `service.py`: thân yêu cầu tới 45 MB và chỉ 1 lượt xử lý;
  - phía FINE: webhook 15 MB (`src/routes/api/public/fine/zalo-webhook.ts`), `zaloAttachmentSchema` (`contentBase64` tối đa 14 MB), `upload-policy.ts` 10 MiB, `zalo-zip-download.server.ts` 10 MiB, `zalo-archive.ts` 100 tệp / 50 MiB.
- **Byte đi qua mọi chặng dưới dạng base64 trong JSON:** CDN → `processor.py download` → gateway → `zalo-file-processor` → gateway → FINE (Cloudflare Worker). FINE giải mã ZIP trong bộ nhớ Worker rồi ghi tạm vào bucket `fine-mcp-files` (giới hạn 25 MiB/tệp).
- **"Lưu" chỉ giữ chữ.** `fine_items` có `originalStorage: "zalo_only"`. Tệp trong ZIP thành từng tài liệu con (`archive_parent_id`); ZIP gốc và byte tạm bị xóa.
- **Thư mục và loại văn bản:**
  - thư mục = nhãn trong "lưu vb <NHÃN>" (`zaloSaveLabel`), mặc định "Từ Zalo";
  - loại văn bản = regex trên danh sách `CATEGORIES` (`zaloLibraryCategory`).
- **Không kiểm tra trùng theo nội dung**, chỉ chống trùng theo id tệp đính kèm.
- **Ý định trong tin** được nhận bằng regex (`src/lib/fine/zalo-request.ts`, `zalo-archive.ts`). LLM của bot không có công cụ thao tác tệp.
- **VPS:**
  - `zalo-file-processor`: 1 GB RAM, 1 CPU, read_only, mạng nội bộ không ra ngoài;
  - gateway: volume `zalo-data:/data`;
  - máy chủ: 4 GB RAM, đã dùng khoảng 1,95 GB; ổ đĩa đã dùng khoảng 25,8 GB, dung lượng trống chưa đọc được qua API.

## 3. Mục tiêu

- **Giới hạn mới:**
  - mỗi tệp đính kèm tối đa **100 MB** (mọi loại tệp đang đọc được);
  - mỗi ZIP giải nén ra tối đa **300 MB** và **500 tệp**;
  - cho phép **ZIP lồng 1 tầng**.
- **Tệp gốc lưu trên VPS** (người dùng quyết định ngày 14/12): cả ZIP gốc và từng tệp đã giải nén. Tải lại được từ FINE.
- **Chữ đọc được** đưa vào kho FINE như hiện nay (`fine_items`), kèm liên kết tới bản gốc.
- **Hiểu yêu cầu bằng AI:**
  - "lưu vào thư mục X" thì lưu vào X;
  - "phân loại" / "phân loại theo năm|cơ quan|loại" thì AI xếp vào thư mục con tương ứng;
  - không nói gì thì lưu vào "Từ Zalo/<tên ZIP hoặc tên tệp>".
- **Chống trùng theo nội dung** (SHA-256, trong phạm vi một chủ tài khoản FINE): tệp trùng không lưu bản thứ hai, và bot nói rõ trùng với tài liệu nào.
- **Trả lời trên Zalo:**
  - trước: một tin "đang xử lý" khi việc kéo dài;
  - sau: một tin tổng kết gồm cây thư mục đã lưu, số tệp đọc được, số tệp trùng, số tệp lỗi kèm lý do ngắn, và link mở trong FINE.

## 4. Không làm (non-goals)

- Không đổi đường đi của tin nhắn chữ, ảnh, âm thanh không kèm yêu cầu lưu.
- Không giải nén RAR/7Z/TAR (vẫn báo "chưa hỗ trợ").
- Không chuyển kho chữ sang VPS: `fine_items` vẫn là kho tra cứu.
- Không làm trang quản lý tệp mới. Chỉ thêm nút "Tải bản gốc" và hiện dung lượng đã dùng ở chỗ đã có.

## 5. Chống mục tiêu (dù chạy được vẫn coi là hỏng)

- Một tệp 100 MB làm chậm hoặc treo việc trả lời chat của những người khác.
- Bot tự gửi, chia sẻ hoặc xuất tệp ra ngoài khi không được yêu cầu.
- Tệp có dấu MẬT bị đọc, lưu chữ hoặc lưu bản gốc.
- Bản gốc tải được mà không cần đăng nhập đúng chủ, hoặc link tải dùng được mãi.
- Đầy đĩa VPS làm gateway Zalo chết.
- Lưu trùng hàng loạt khi người dùng gửi lại cùng ZIP.

## 6. Ràng buộc

- Giữ nguyên các chặn an toàn hiện có:
  - chỉ tải từ máy chủ tệp Zalo/Google trong danh sách, HTTPS, ghim IP;
  - chặn tệp chạy được;
  - chặn đường dẫn lạ trong ZIP (zip-slip, symlink);
  - ZIP mã hóa bị từ chối;
  - tỷ lệ nén tối đa 100;
  - dấu MẬT chặn cả gói.
- Bộ đọc tài liệu vẫn chạy trong container không có mạng, read_only, giới hạn tài nguyên.
- VPS 4 GB RAM: không tệp nào được nạp nguyên vào bộ nhớ. Tải và giải nén phải ghi thẳng ra đĩa theo luồng.
- Cloudflare Worker phía FINE: không nhận byte tệp lớn. Mỗi yêu cầu từ gateway sang FINE phải dưới 10 MB.
- Repo `fine-ai` đồng bộ Lovable: không viết lại lịch sử; nhánh `main` luôn chạy được; theo `AGENTS.md` (dry-run nếu đụng hàm hoặc trigger ghi `fine_items`).
- Triển khai VPS (kéo ảnh mới, đổi compose) chỉ làm khi chủ dự án cho phép từng lần.

## 7. Các hướng đã cân nhắc

1. **Nâng số giới hạn tại chỗ, vẫn chuyển base64 sang FINE.**
   - Ít sửa nhất.
   - Nhưng ZIP 100 MB thành khoảng 135 MB base64 đi qua Worker (bộ nhớ khoảng 128 MB) và webhook 15 MB, nên không chạy được.
   - Loại.
2. **FINE tự tải tệp từ CDN Zalo vào Supabase Storage theo luồng.**
   - Bỏ được chặng base64.
   - Nhưng giải nén và OCR vẫn phải chạy trong Worker (30 giây, ít bộ nhớ).
   - Bucket 25 MiB, muốn lớn hơn phải nâng gói.
   - Trái với quyết định lưu bản gốc trên VPS.
   - Loại.
3. **Việc nặng làm trên VPS, FINE chỉ nhận danh sách tệp và chữ** (chọn).
   - Gateway tải về đĩa, giải nén và đọc chữ ngay trên VPS; giữ bản gốc trong một volume riêng.
   - FINE nhận bản kê (tên, đường dẫn, kích thước, SHA-256, trạng thái) và chữ chia thành nhiều phần.
   - Tải bản gốc qua link có chữ ký, hết hạn nhanh.
   - Hợp với quyết định giữ bản gốc trên VPS. Byte lớn không bao giờ đi qua FINE. Dùng lại cơ chế "tác vụ tệp" bền (`file_jobs.py`) đã có.

## 8. Thiết kế đã chốt

### 8.1 Lưu trữ trên VPS

- **Volume mới `fine-originals`:**
  - gateway gắn tại `/originals` có quyền ghi;
  - `zalo-file-processor` gắn read-only tại `/originals`.
- **Bố cục:** `/originals/<ownerHash>/<sha256[0:2]>/<sha256>`.
  - Tệp được lưu theo nội dung, nên tệp trùng trên đĩa chỉ có một bản.
  - Metadata nằm trong `/originals/<ownerHash>/index.jsonl` (hoặc SQLite) gồm sha256, size, mime, tên gốc, thời điểm nhận, số tài liệu FINE đang dùng.
  - `ownerHash` = HMAC của owner UUID, để không lộ id trên đĩa.
- **Hạn mức:**
  - mỗi chủ 5 GB (`ORIGINALS_QUOTA_PER_OWNER`);
  - toàn VPS dừng nhận bản gốc khi đĩa trống dưới 5 GB (`ORIGINALS_MIN_FREE`).
  - Vượt hạn mức thì vẫn đọc và lưu chữ, nhưng không giữ bản gốc, và bot nói rõ điều đó.
- **Xóa:**
  - xóa tài liệu trong FINE thì FINE gọi gateway giảm số tài liệu đang dùng; về 0 thì xóa tệp sau 7 ngày (để còn hoàn tác);
  - không tự xóa theo thời gian.
- **Sao lưu:** ngoài phạm vi mã. Ghi trong README: volume này cần snapshot Hostinger định kỳ.

### 8.2 Luồng xử lý

1. FINE nhận tin như hiện nay (webhook). Nếu tin có tệp và yêu cầu lưu hoặc giải nén (xem 8.4), FINE gọi gateway `POST /api/connections/:id/ingest` với `{msgId, threadId, attachmentKey, plan}`.
   - `plan` gồm thư mục đích và cách phân loại.
   - FINE trả lời Zalo ngay một tin "Em nhận rồi, đang lưu…" như hiện có.
2. **Gateway tạo tác vụ bền** (dùng lại khung `file_jobs.py` / `gateway-jobs.mjs`, khóa theo `owner+connection+msgId+attachmentKey`).
   - Tải tệp từ CDN theo luồng vào `/originals/tmp/…`, tối đa 100 MB, hạn 300 giây, giữ các kiểm tra host/IP/redirect hiện có.
   - Tính SHA-256 khi tải.
3. **Nếu là ZIP:**
   - Giải nén theo luồng vào thư mục tạm trên volume, với các giới hạn mới và đủ các chặn an toàn ở mục 6.
   - ZIP lồng bên trong được giải thêm đúng 1 tầng.
   - Mỗi tệp con được tính SHA-256 rồi chuyển vào kho theo nội dung.
   - ZIP gốc cũng được giữ.
4. **Đọc chữ từng tệp:** gateway gọi `zalo-file-processor` với **đường dẫn** read-only, không gửi base64. Bộ đọc giữ nguyên giới hạn trang, OCR và chặn MẬT.
   - Một tệp gặp MẬT thì dừng cả gói, xóa mọi bản gốc của gói vừa nhận và báo lỗi (giữ quy tắc "dấu MẬT chặn cả gói").
5. **Gateway đẩy kết quả sang FINE** bằng webhook có chữ ký (`/api/public/fine/zalo-ingest`), mỗi yêu cầu dưới 8 MB:
   - lần 1: bản kê, gồm `[{fileId, path trong ZIP, name, size, sha256, mime, textState, error?}]`;
   - các lần sau: chữ của từng tệp, cắt theo 500.000 ký tự mỗi phần (khớp giới hạn tài liệu của `zalo-library.ts`);
   - lần cuối: `done`.
   - Gửi lại thì không tạo bản thứ hai (khóa idempotent theo `jobKey+fileId+part`).
6. **FINE lưu** (xem 8.3, 8.5), rồi gửi Zalo một tin tổng kết.
7. **Tiến độ:** quá 60 giây mà chưa xong thì bot gửi thêm một tin tiến độ (đã đọc x/y tệp). Không gửi thêm lần nào nữa cho tới tin tổng kết.

### 8.3 Lưu trong FINE

- **Mỗi tệp đọc được thành một `fine_items` như hiện nay**, thêm:
  - `originalStorage: "vps"`;
  - `original: {fileId, sha256, size, mime, name}`;
  - `folder` theo kế hoạch phân loại.
- **ZIP gốc** thành một `fine_items` loại "tệp gốc" không có chữ, có danh sách tệp con. Nếu `fine_items` không hợp loại này thì dùng bảng mới `fine_originals` (xem mục 10).
- **Chống trùng:**
  - trước khi lưu, tìm `fine_items` cùng owner có `original.sha256` bằng nhau;
  - có rồi thì không tạo mới, chỉ ghi vào tin tổng kết "trùng với <tên tài liệu> (<thư mục>)".
- **Tải bản gốc:**
  - nút "Tải bản gốc" trên tài liệu gọi server function của FINE;
  - server function kiểm tra chủ, rồi xin gateway một link ký `https://<DOMAIN>/o/<token>`;
  - link có HMAC, hạn 10 phút, gắn với sha256 và owner, dùng một lần;
  - caddy chuyển `/o/*` cho gateway; gateway trả tệp theo luồng.
  - Byte không đi qua Worker.
- **Dung lượng đã dùng** hiện ở trang Trợ lý Zalo, đọc từ gateway.

### 8.4 Hiểu yêu cầu

- Thêm bước phân tích yêu cầu bằng LLM (cùng nhà cung cấp và cách tính token như trả lời bot hiện nay). Kết quả có cấu trúc:
  `{save: bool, unzip: bool, analyze: bool, folder: string|null, classify: null | ["loai"|"co_quan"|"nam"], note: string|null}`.
- Regex hiện có (`zaloSaveRequested`, `zaloSaveLabel`, `zaloArchiveChoice`…) chạy trước như bộ lọc rẻ. Chỉ khi tin có tệp và có dấu hiệu lưu/giải nén/phân loại mới gọi LLM. LLM lỗi thì quay về kết quả regex.
- Quy tắc:
  - ZIP kèm "lưu" mà không nói "giải nén" vẫn giải nén. Mặc định của Javis Fine cũng vậy; người dùng muốn giữ nguyên thì nói "không giải nén".
  - `folder` chỉ nhận chữ, số, khoảng trắng, `-`, `_`, `/` (tối đa 3 cấp, 80 ký tự).

### 8.5 Phân loại

- `classify` rỗng thì mọi tệp vào `folder` (hoặc "Từ Zalo/<tên gốc>").
- `classify` có giá trị thì cho mỗi tệp:
  - đọc 3.000 ký tự đầu và tên tệp;
  - gọi LLM một lần cho cả lô (tối đa 50 tệp mỗi lần), trả `{loai_van_ban, co_quan, nam}`;
  - mỗi trường chỉ điền khi thấy trong văn bản, không đoán.
  - Đường dẫn = `folder/<giá trị theo thứ tự yêu cầu>`, thiếu giá trị thì dùng "Chưa rõ".
- `category` (danh sách `CATEGORIES`) vẫn tính như hiện nay, để không phá bộ lọc cũ.

### 8.6 Lỗi và thông báo

- Mỗi lỗi có một câu ngắn bằng tiếng Việt, nói rõ phải làm gì:
  - "ZIP có mật khẩu, anh/chị gửi bản không mật khẩu";
  - "tệp 140 MB vượt giới hạn 100 MB";
  - "kho bản gốc đầy, đã lưu chữ, chưa giữ bản gốc".
- Tệp lỗi trong ZIP không làm hỏng các tệp khác, trừ trường hợp MẬT.
- Gateway hoặc FINE khởi động lại giữa chừng thì tác vụ chạy tiếp từ bước đã ghi. Không gửi lặp tin tổng kết.

## 9. Kiểm thử bắt buộc

- **Bộ xử lý / gateway:**
  - tải theo luồng 100 MB (giả lập CDN) mà RAM tăng dưới 50 MB;
  - từ chối tệp 101 MB theo Content-Length và theo đếm byte thật;
  - ZIP lồng 1 tầng được giải, tầng 2 bị từ chối;
  - zip-slip, symlink và ZIP mã hóa bị chặn;
  - MẬT xóa sạch bản gốc của gói;
  - vượt hạn mức thì vẫn lưu chữ;
  - link `/o/` hết hạn, dùng lần 2, sai owner đều bị từ chối.
- **FINE:**
  - webhook ingest chia phần và gửi lại không tạo bản trùng;
  - chống trùng theo sha256;
  - parser yêu cầu với khoảng 20 câu mẫu tiếng Việt;
  - phân loại không bịa giá trị khi văn bản không có.
- **Chạy thật trên VPS** với `2110161.zip` sau khi được phép triển khai.

## 10. Các điểm đã chốt sau vòng kiểm tra (quyết định của người thiết kế, chủ dự án có thể sửa)

- **Chủ của tệp:** là tài khoản FINE mà FINE đã xác định cho tin nhắn (chủ nick, hoặc khách thuê được ánh xạ qua `zaloTenantMessageOwner`). FINE truyền `fineOwner` trong lệnh `ingest`. Gateway tin giá trị này vì lệnh đã được ký bằng `GATEWAY_SECRET`. Hạn mức, chống trùng và quyền tải đều tính theo `fineOwner`, không theo `c.owner` của nick.
- **Trả kết quả:** đẩy bằng webhook ký (đường đẩy tin hiện đang chạy trên VPS). Nếu một tác vụ quá 10 phút chưa `done`, cron của FINE gọi `GET /api/connections/:id/ingest/:job` để kéo bản kê và các phần còn thiếu. Hai đường dùng chung khóa idempotent.
- **Xóa:** đưa tài liệu vào thùng rác không giảm số đếm. Chỉ khi xóa hẳn (hết 30 ngày hoặc xóa vĩnh viễn) mới giảm. Khôi phục không cần làm gì thêm.
- **MẬT:** chỉ xóa những bản gốc mà gói này mới thêm vào (số đếm về 0). Tệp có sẵn từ trước và đang được tài liệu khác dùng thì giữ nguyên, nhưng không tạo liên kết mới.
- **Trùng:**
  - tính trên toàn kho của chủ (không tính thùng rác);
  - trùng thì không tạo tài liệu mới, kể cả khi yêu cầu nói thư mục khác. Tin tổng kết ghi "đã có ở <thư mục>";
  - tài liệu cũ đang nằm trong thùng rác thì coi như chưa có: tạo tài liệu mới, dùng lại bản gốc.
- **Tách tải nặng:** thêm container `zalo-ingest-worker` riêng (cùng ảnh `fine-zalo-files`, 1 CPU, 1 GB, mạng nội bộ, đọc/ghi `/originals`) cho tác vụ lưu. `zalo-file-processor` hiện có tiếp tục phục vụ việc đọc tệp trong chat. Mỗi worker xử lý một tác vụ tại một thời điểm, các tác vụ khác xếp hàng.
- **Đĩa:** trước khi triển khai, đọc dung lượng đĩa VPS và đặt `ORIGINALS_QUOTA_PER_OWNER` / `ORIGINALS_MIN_FREE` theo số thật. Mặc định 5 GB / 5 GB.

- **Ai được ra lệnh lưu** (chủ dự án chọn, 14/12): chỉ chủ nick đã xác minh (`owner_zalo_ids`, hoặc khách thuê với nick của chính họ). Người khác trong nhóm @bot kèm "lưu" thì bot vẫn đọc và phân tích như hiện nay, không lưu, và nói ngắn: "Chỉ chủ nick mới lưu vào kho được."
- **Token** (chủ dự án chọn, 14/12):
  - bước hiểu yêu cầu là cuộc gọi hệ thống, không trừ Token;
  - bước phân loại trừ Token như đọc tệp hiện nay;
  - gói từ 20 tệp cần phân loại thì bot hỏi xác nhận trước (theo kiểu `zaloLargeFileConfirmation`), nêu số tệp và Token ước tính;
  - chỉ lưu, không phân loại, thì không phải hỏi.

## 11. Để người làm tự quyết

- Dùng `fine_items` hay bảng mới `fine_originals` cho bản ghi ZIP gốc: chọn cách ít đụng dữ liệu cũ nhất. Đụng hàm hoặc trigger của `fine_items` thì phải dry-run theo `AGENTS.md`.
- Metadata kho gốc: JSONL hay SQLite.
- Tên và đường đi chính xác của endpoint, miễn giữ chữ ký HMAC như webhook hiện có.
