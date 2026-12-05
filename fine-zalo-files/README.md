# Bộ xử lý file cục bộ cho gateway Zalo VPS

Gói này cung cấp bộ tải/xử lý cho nguồn gateway `pegasus3009/fine-zalo-gateway` tại revision `fbb81e1`. Bản gateway đã nối nằm ở thư mục anh em `fine-zalo-gateway`; listener `pushTick` đọc đúng attachment `{url,description,type}` của javis-zalo v1.14.0, tải bytes, xử lý rồi đẩy kết quả bằng webhook ký hiện hữu. Chưa triển khai trên VPS hay thử nick thật.

## Cài trên VPS Linux

Cần Docker Compose. Giữ nguyên dữ liệu/secret và **tên Compose project hiện đang dùng** để không tạo volume tài khoản mới. Giải gói nguồn có hai thư mục anh em rồi chạy trong `fine-zalo-gateway`:

```sh
docker compose build
docker compose up -d
```

Tải file diễn ra ở gateway bằng Python; xử lý tài liệu ở container riêng chỉ có mạng Docker `internal: true`, không ra Internet, không có cookie/secret, không mount thư mục gateway hay Docker socket. OCR dùng Tesseract `vie+eng`, PDF dùng Poppler, `.doc` dùng LibreOffice. Container không ghi hệ thống gốc, không đặc quyền, giới hạn 1 GiB RAM/1 CPU/64 tiến trình/128 MiB tạm; tiến trình con bị dừng cả cây sau timeout. Không gửi hồ sơ cho dịch vụ ngoài.

## Điểm nối vào gateway hiện hữu

```js
import { receiveZaloFile } from './fine-zalo-files/gateway-files.mjs';

// Chỉ gọi sau khi gateway xác minh owner/nick và phạm vi cuộc chat được cho phép.
const result = await receiveZaloFile(
  { owner, connectionId, msgId, threadId },
  { fileName, key: attachmentId, downloadUrl },
  { stateDir: privateStateDirectory, onState: handleLocalFileStatus }
);
if (!result.duplicate) {
  // Đưa result.attachment vào attachments của tin tương ứng bằng publisher
  // webhook ký hiện hữu; không gọi một API tải file giả định nào.
}
```

Nhận `contentBase64` hoặc `downloadUrl`/`fileUrl`/`url`/`href`. URL chỉ tải HTTPS CDN Zalo: `zadn.vn`, `zdn.vn`, `zalo.me`, `zaloapp.com` và subdomain. DNS được kiểm tra toàn bộ địa chỉ và ghim IP khi kết nối; TLS vẫn kiểm hostname CDN. Không nhận cookie/header tùy ý, không theo redirect, không tải IP/private/loopback/metadata. Nếu URL cần cookie hoặc host CDN khác, cần adapter **cục bộ đã kiểm tra** trong gateway; không mở allowlist tổng quát.

## Giới hạn và trạng thái

- 10 MiB mỗi file, 30 giây tải; 120 giây xử lý, container bị dừng cả cây tiến trình sau timeout.
- `.doc`, `.docx`, `.pdf`, `.txt`, `.md`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.zip`; chỉ UTF-8 cho file chữ.
- PDF tối đa 80 trang; mỗi trang có chữ đọc trực tiếp, trang ít chữ OCR tiếng Việt cục bộ, không bỏ trang scan trong PDF hỗn hợp.
- Ảnh tối đa 20 triệu điểm ảnh, một khung; PDF raster dài nhất 2400 pixel.
- ZIP tối đa 100 tệp (không tính thư mục, tối đa 300 mục), tổng giải nén 50 MiB, từng file 10 MiB, tỷ lệ tối đa 100; từ chối đường dẫn `..`, tuyệt đối/Windows, symlink, tên trùng, ZIP lồng/mã hóa, file ngoài allowlist và CRC sai. Kiểm tra trước, không giải nén ra cây thư mục tùy ý.
- Đọc mọi file ZIP, ghép thành một Markdown có tên từng file dưới attachment ZIP gốc để không bị giới hạn 3 attachment/tin của webhook cắt mất file.
- Tối đa 1.000.000 ký tự chữ tổng; vượt giới hạn báo lỗi, không cắt. Dấu MẬT/TỐI MẬT/TUYỆT MẬT ở bất kỳ dòng nào của chữ đọc/OCR chặn **toàn bộ** archive và không trả bytes/chữ cho FINE.
- Trạng thái `received` → `processing` → `done`/`error` được lưu cục bộ; nhật ký trạng thái không giữ nội dung/URL. Kết quả đầy đủ giữ riêng ở file 0600 để lần gửi webhook lỗi không phải OCR lại, bị xóa ngay sau xác nhận webhook; cache chưa gửi hết hạn 1 giờ và được dọn mỗi 10 phút. Khóa file riêng theo owner/nick/tin/attachment chống chạy lại, kể cả restart; tác vụ bị ngắt không tự chạy lại. Các trạng thái không tự gửi tin Zalo.
- Gateway giới hạn 3 tin mỗi tick, giữ cursor khi còn backlog, mỗi webhook chỉ có một tin để tránh tổng file vượt 15 MB. FINE tab Kênh hiện trạng thái file gần nhất của nick khi bấm Cập nhật trạng thái; lỗi file cuối hiện trong Hộp thư.
- Chỉ gửi **kết quả cuối** bằng webhook hiện hữu: `processingState: done` + `extractedText` + bytes, hoặc `processingState: error` + `processingError`. Không gửi lại cùng message ở trạng thái trung gian vì Bot hiện khóa xử lý một lần/tin.
- Không có lệnh lưu thì không ghi tài liệu vào Kho. Thư mục tạm container tự mất khi kết thúc; lifecycle chữ trích tạm trong FINE vẫn thuộc cơ chế attachment hiện hữu, chưa thay TTL trong lượt này.

**Đã nối mã nguồn gateway thật, chưa cài bản cập nhật lên VPS, chưa thử nick thật và chưa xuất bản FINE.** Không cần gửi cookie, file phiên hoặc secret; giữ các biến hiện có khi cập nhật. Bản này là nguồn cập nhật cục bộ, không tự ghi lên kho GitHub hoặc thay image `latest` đang chạy.