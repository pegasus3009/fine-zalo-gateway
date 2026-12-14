# Bot Zalo FINE AI: tệp lớn và lưu bản gốc trên VPS. Kế hoạch triển khai

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Khi chủ nick gửi một tệp tới 100 MB (kể cả ZIP) kèm lệnh "lưu", bot Fineai:
- giữ bản gốc trên VPS;
- giải nén ZIP;
- đưa chữ vào Kho FINE theo thư mục hoặc phân loại trong yêu cầu, có chống trùng;
- trả một tin tổng kết.

**Architecture:**
- Gateway (Node, có mạng) tải tệp theo luồng xuống volume `fine-originals`.
- Container mới `zalo-ingest-worker` (Python, không mạng, cùng ảnh `fine-zalo-files`) làm ba việc: giải nén, cất bản gốc theo SHA-256, đọc chữ. Kết quả ghi thành bản kê và các phần chữ.
- Gateway đẩy bản kê và chữ sang webhook mới của FINE, mỗi yêu cầu dưới 8 MB. FINE lưu `fine_items`, phân loại bằng AI và gửi tin tổng kết.
- Bản gốc tải về qua link ký `/o/<token>` do gateway phục vụ.

**Tech Stack:**
- Gateway: Node 20 + express 5, kiểm thử bằng `node:test`.
- Bộ xử lý: Python 3 stdlib, kiểm thử bằng `unittest`.
- FINE: TanStack Start trên Cloudflare, Supabase, kiểm thử bằng vitest. Migration nằm trong `drizzle/migrations` và do Lovable áp dụng.

**Spec:** `docs/superpowers/specs/2026-12-14-zalo-tep-lon-design.md` (repo fine-zalo-gateway, nhánh `claude/tep-lon`).

## Global Constraints

**Giới hạn:**
- Tệp đính kèm tối đa **100 MB** (104857600 byte).
- ZIP giải nén tối đa **300 MB** (314572800 byte) và **500 tệp**. ZIP lồng nhau chỉ giải **1 tầng**.
- Tỷ lệ nén tối đa 100. ZIP mã hóa bị từ chối. Tệp chạy được bị từ chối.
- Hạn tải: 300 giây.
- Hạn mức bản gốc: `ORIGINALS_QUOTA_PER_OWNER` mặc định 5 GB, `ORIGINALS_MIN_FREE` mặc định 5 GB.
- Mỗi yêu cầu gateway → FINE dưới **8 MB**. Chữ chia thành phần 500.000 ký tự.

**Link tải bản gốc:** HMAC, hạn **10 phút**, dùng **một lần**, gắn với `sha256` và `fineOwner`.

**Quyền và Token:**
- Chỉ chủ nick đã xác minh (`owner_zalo_ids`, hoặc khách thuê với nick của chính họ) được ra lệnh lưu. Người khác nhận câu: "Chỉ chủ nick mới lưu vào kho được."
- Bước hiểu yêu cầu: không trừ Token.
- Bước phân loại: trừ Token như đọc tệp. Từ 20 tệp cần phân loại trở lên thì hỏi xác nhận trước.

**Dấu MẬT:** chặn cả gói. Chỉ xóa bản gốc mà gói đó mới thêm (số đếm về 0).

**Chống trùng:** theo `sha256` trong phạm vi `fineOwner`, không tính thùng rác. Trùng thì không tạo tài liệu mới; tin tổng kết ghi "đã có ở <thư mục>".

**Xóa:** chỉ giảm số đếm khi xóa vĩnh viễn. Về 0 thì xóa tệp sau 7 ngày.

**Mã và văn bản:**
- Mọi câu cho người dùng viết bằng tiếng Việt, không dùng ký tự gạch dài (em dash). Định danh trong mã bằng tiếng Anh.
- Repo `fine-ai`: không viết lại lịch sử đã đẩy; theo `AGENTS.md`; mỗi thay đổi kèm một tệp `changelog.d/<ngày>-<slug>.md`.
- Repo gateway: tăng `package.json` version lên **1.16.0**; thêm mục README "v1.16.0".

**Hành động ra ngoài:** triển khai VPS, đẩy lên `main`, migration Supabase, mỗi việc chỉ làm khi chủ dự án cho phép.

## Review Focus

- **ZIP có tên tệp tiếng Việt mã hóa CP437/UTF-8 lẫn lộn:** tên trong bản kê và kho phải đọc đúng dấu, không thành ký tự rác. Test nằm ở Task A3.
- **Cùng một ZIP gửi hai lần liên tiếp, lần hai khi lần một chưa xong:** chỉ một tác vụ chạy, lần hai nhận "đang xử lý tệp này". Test ở Task A5 và Task B3.
- **Gateway khởi động lại giữa lúc đẩy phần chữ:** FINE nhận đủ, không trùng, tin tổng kết gửi đúng một lần. Test ở Task B3.
- **Đĩa đầy hoặc vượt hạn mức giữa chừng:** tệp đã đọc vẫn lưu chữ, tin tổng kết nói rõ tệp nào không giữ được bản gốc. Test ở Task A2 và Task A4.
- **Tệp trong ZIP trùng nhau (cùng nội dung, khác tên):** một bản gốc, hai dòng bản kê, một tài liệu FINE, dòng còn lại báo trùng. Test ở Task A4 và Task B3.

---

## Phần A: repo `fine-zalo-gateway` (nhánh `claude/tep-lon`)

### Task A1: Tải tệp theo luồng xuống đĩa

**Files:**
- Modify: `fine-zalo-files/processor.py`
- Test: `fine-zalo-files/test_drive_and_limits.py`

**Interfaces:**
- Produces: `download_to(url: str, dest: Path, limit: int = MAX_INGEST, resolver=..., connection_factory=..., sleep=...) -> tuple[int, str]`, trả `(size, sha256_hex)`; hằng `MAX_INGEST = 100 * 1024 * 1024`, `INGEST_DOWNLOAD_SECONDS = 300`. CLI: `python3 processor.py download-to` đọc `{"url","dest","fileName"}` trên stdin, in `{"ok":true,"size":..,"sha256":..}`.

- [ ] **Step 1: Write failing tests**
  - `test_download_to_streams_without_buffering`: CDN giả trả 100 MB theo khối 64 KiB, đo `tracemalloc` peak < 50 MB, `size == 104857600`, `sha256` đúng.
  - `test_download_to_rejects_content_length_over_limit`: `Content-Length: 104857601` → `FileError` chứa "vượt 100 MB".
  - `test_download_to_rejects_stream_over_limit_without_length`: không có Content-Length, 101 MB → `FileError`, `dest` không còn tồn tại.
  - `test_download_to_keeps_host_checks`: host `evil.example` → `FileError` giống `download`.
- [ ] **Step 2: Run** `cd fine-zalo-files && python3 -m unittest test_drive_and_limits -v`. Expected: 4 FAIL (`download_to` chưa có).
- [ ] **Step 3: Implement `download_to`.**
  - Dùng chung `validate_url` và vòng redirect / 202 với `download`.
  - Ghi vào `dest.with_suffix('.part')` mở bằng `O_CREAT|O_EXCL`, `hashlib.sha256` cập nhật theo khối, xong thì `os.replace` sang `dest`. Lỗi thì xóa `.part`.
  - Thêm nhánh `download-to` trong `main()`.
- [ ] **Step 4: Run lại.** Expected: PASS. Chạy cả `python3 -m unittest discover -v`; các test cũ phải PASS.
- [ ] **Step 5: Commit** `git commit -m "Bộ xử lý: tải tệp tới 100 MB theo luồng xuống đĩa"`

### Task A2: Kho bản gốc theo nội dung

**Files:**
- Create: `fine-zalo-files/originals.py`
- Test: `fine-zalo-files/test_originals.py`

**Interfaces:**
- Produces: `class Originals(root: Path, secret: bytes, quota: int, min_free: int)`:
  - `owner_key(fine_owner: str) -> str`: HMAC-SHA256 hex 32 ký tự đầu.
  - `put(fine_owner, src: Path, sha256: str, name: str, mime: str) -> PutResult`: `PutResult = {stored: bool, new_blob: bool, reason: str|None}`. Nếu đã có thì tăng `refs`, xóa `src`. Vượt hạn mức hoặc đĩa trống dưới `min_free` thì `stored=False` và `reason` là câu tiếng Việt.
  - `release(fine_owner, sha256) -> int`: giảm `refs`, trả số còn lại; về 0 thì ghi `zero_at`.
  - `drop_new(fine_owner, sha256s: list[str])`: dùng cho MẬT; chỉ xóa blob có `refs` về 0 sau khi trừ.
  - `path(fine_owner, sha256) -> Path | None`.
  - `usage(fine_owner) -> {bytes, files, quota}`.
  - `sweep(now) -> int`: xóa blob có `refs = 0` và `zero_at` cũ hơn 7 ngày.
- Bố cục: `<root>/<ownerKey>/<sha[0:2]>/<sha>`. Metadata để trong SQLite `<root>/index.db`, bảng `blobs(owner_key, sha256, size, mime, name, refs, zero_at, created_at, PRIMARY KEY(owner_key, sha256))`.

- [ ] **Step 1: Write failing tests**
  - `test_put_twice_same_content_one_blob_refs_2`
  - `test_put_over_quota_returns_not_stored_with_reason`, với `reason` chứa "hạn mức"
  - `test_min_free_blocks_store`: thay `shutil.disk_usage` bằng mock
  - `test_drop_new_keeps_blob_used_by_older_document`: blob `refs=2` trước, `drop_new` → còn `refs=1`, tệp vẫn tồn tại
  - `test_release_then_sweep_after_7_days_deletes`, `test_sweep_before_7_days_keeps`
  - `test_owner_keys_isolate_usage`
- [ ] **Step 2: Run** `python3 -m unittest test_originals -v`. Expected: FAIL (module chưa có).
- [ ] **Step 3: Implement `originals.py`.** Mỗi lần ghi SQLite mở transaction `BEGIN IMMEDIATE`; chuyển tệp bằng `os.replace` trong cùng volume; thư mục mode 0700.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Kho bản gốc theo SHA-256, hạn mức và dọn sau 7 ngày"`

### Task A3: Giải nén ZIP ra đĩa an toàn

**Files:**
- Create: `fine-zalo-files/unpack.py`
- Test: `fine-zalo-files/test_unpack.py`

**Interfaces:**
- Consumes: `processor.safe_name`, `processor.FileError`, danh sách đuôi tệp chạy được đang có trong `processor.py`.
- Produces: `unpack_zip(src: Path, dest: Path, max_total=314572800, max_files=500, max_ratio=100, nested_depth=1) -> list[Member]`, với `Member = {path: str, file: Path, size: int, sha256: str, error: str|None}`.
  - `path` là đường dẫn trong ZIP, ZIP lồng thì nối dạng `con.zip/a.pdf`.
  - Tệp bị từ chối riêng lẻ (đuôi lạ, chạy được) cho ra `Member` có `error`. Lỗi của cả gói (đường dẫn lạ, mã hóa, vượt tổng) thì raise `FileError`.

- [ ] **Step 1: Write failing tests**
  - `test_unpack_streams_members_to_disk_with_sha256`
  - `test_zip_slip_and_absolute_and_symlink_rejected`
  - `test_encrypted_zip_rejected`, kèm câu "ZIP có mật khẩu, anh/chị gửi bản không mật khẩu"
  - `test_ratio_over_100_rejected`
  - `test_over_500_files_rejected_with_count`
  - `test_nested_one_level_unpacked_two_levels_rejected`
  - `test_vietnamese_names_cp437_flag_and_utf8_flag_both_decode`: tên "Kế hoạch.pdf" lưu cả hai kiểu đều ra đúng
  - `test_executable_member_marked_error_others_ok`
- [ ] **Step 2: Run** `python3 -m unittest test_unpack -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Đọc theo khối từ `ZipFile.open(entry)` và đếm byte thật, không tin `file_size`.
  - Tên tệp: nếu cờ UTF-8 (bit 11) tắt thì thử `cp437 → utf-8`, lỗi thì giữ cp437, rồi chuẩn hóa NFC.
  - Ghi vào `dest/<index>` (không dùng tên gốc làm đường dẫn đĩa).
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Giải nén ZIP ra đĩa: 300 MB, 500 tệp, lồng 1 tầng"`

### Task A4: Tác vụ ingest trong worker không mạng

**Files:**
- Create: `fine-zalo-files/ingest.py`, `fine-zalo-files/ingest_service.py`
- Modify: `fine-zalo-files/processor.py` (thêm `extract_path`)
- Test: `fine-zalo-files/test_ingest.py`

**Interfaces:**
- Consumes: `Originals` (A2), `unpack_zip` (A3), `processor.extract`, `processor.classified`.
- Produces:
  - `processor.extract_path(name: str, path: Path, work: Path, deadline: float) -> str`
    - PDF đọc thẳng từ `path`;
    - loại khác đọc byte, giữ giới hạn trang và OCR hiện có;
    - giới hạn byte của từng loại nâng lên `MAX_INGEST`.
  - Thư mục tác vụ `/originals/jobs/<jobKey>/`:
    - `request.json` (do gateway ghi): `{fineOwner, fileName, source: "source.bin", sha256, plan}`;
    - `state.json`: `{state: "queued"|"running"|"done"|"failed", done: int, total: int, error: str|None}`;
    - `manifest.json`: `[{fileId, path, name, size, sha256, mime, stored: bool, storeNote: str|None, textState: "ok"|"error"|"empty", error: str|None, parts: int}]`;
    - `text/<fileId>.<n>.txt`, mỗi phần tối đa 500000 ký tự.
  - `run_job(root: Path, job_key: str, originals: Originals) -> None`: chạy lại được; bỏ qua tệp đã có trong `manifest.json`.
    - `fileId` = `sha256[:16]` + chỉ số dòng, để hai tệp trùng nội dung vẫn có 2 dòng.
    - Gặp MẬT ở bất kỳ tệp nào: dừng, gọi `originals.drop_new` với các sha mà gói này mới thêm, `state=failed`, `error = "Tài liệu có dấu MẬT bị chặn; không lưu tệp nào trong gói."`.
  - `ingest_service.py`: HTTP cổng 8092, chỉ nhận trong mạng nội bộ.
    - `POST /ingest/start` (header `x-file-job`, 64 hex): chạy `run_job` trong tiến trình con, một tác vụ mỗi lần, trả `{started: bool}`;
    - `GET /health`.
    - Sau mỗi tác vụ gọi `originals.sweep`.

- [ ] **Step 1: Write failing tests**, dùng ZIP 3 tệp mẫu và `FINE_FILE_SANDBOX=1` với PDF có chữ sẵn:
  - `test_job_writes_manifest_and_text_parts`
  - `test_job_resumes_after_crash_without_duplicating_rows`
  - `test_duplicate_members_one_blob_two_rows`
  - `test_classified_member_fails_job_and_drops_only_new_blobs`
  - `test_quota_exceeded_keeps_text_marks_stored_false`
  - `test_single_pdf_not_zip_is_one_row`
- [ ] **Step 2: Run** `python3 -m unittest test_ingest -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `extract_path`, `run_job`, `ingest_service.py`. Ghi `manifest.json` và `state.json` bằng cách ghi tệp tạm rồi `os.replace`.
- [ ] **Step 4: Run** `python3 -m unittest discover -v`. Expected: PASS hết.
- [ ] **Step 5: Commit** `git commit -m "Tác vụ ingest: cất bản gốc, đọc chữ, chạy tiếp sau gián đoạn"`

### Task A5: Gateway, endpoint ingest, đẩy kết quả và link tải

**Files:**
- Create: `src/ingest.mjs`
- Modify: `src/server.js` (gắn route, khởi động vòng đẩy)
- Test: `test/ingest.test.mjs`

**Interfaces:**
- Consumes: `connFor`, `ownerOf`, `wrap`, `gatewayFile` (src/file-messages.mjs), `signBody` / `postWebhook` (src/server.js, chuyển `signBody` sang `src/ingest.mjs` để test được), CLI `processor.py download-to` (A1), `ingest_service` (A4).
- Produces:
  - **`POST /api/connections/:id/ingest`**
    - body `{fineOwner: uuid, message, plan: {folder: string|null, classify: string[]|null}}`
    - `jobKey = sha256(JSON.stringify([fineOwner, connectionId, msgId, file.url || file.fileName]))`
    - Trả `{jobKey, state}`. Gọi lại cùng tin thì trả tác vụ cũ, không tạo mới.
  - **`GET /api/connections/:id/ingest/:jobKey?part=<fileId>.<n>`**
    - không có `part` thì trả `{state, manifest}`;
    - có `part` thì trả `{fileId, n, text}`.
  - **`POST /api/originals/link`** body `{fineOwner, sha256, name}` → `{url}` dạng `https://${DOMAIN}/o/<token>`.
    - `token = base64url(json{o,s,n,exp,nonce}) + "." + hmac`.
    - Hạn 600 giây. `nonce` ghi vào `${DATA}/link-nonces` để dùng một lần.
  - **`GET /o/:token`**: trả tệp theo luồng, `Content-Disposition: attachment; filename*=UTF-8''<tên>`.
  - **`POST /api/originals/release`** body `{fineOwner, sha256}`.
  - **`GET /api/originals/usage?fineOwner=`**.
  - **Vòng đẩy** `pumpIngest()` mỗi 3 giây, cho tác vụ `done` hoặc `failed` chưa giao hết. POST tới `FINE_INGEST_URL` (biến mới, mặc định thay `zalo-webhook` bằng `zalo-ingest` trong `FINE_WEBHOOK_URL`), cùng chữ ký `x-fine-timestamp` / `x-fine-signature`. Thứ tự:
    1. `{kind: "manifest", jobKey, fineOwner, connectionId, msgId, threadId, fileName, plan, state, error, manifest}`;
    2. mỗi phần `{kind: "part", jobKey, fileId, n, text}`;
    3. `{kind: "done", jobKey}`.
    - Mỗi body dưới 8 MB.
    - Ghi con trỏ đã giao vào `${DATA}/ingest/<jobKey>.sent.json`. Lỗi thì giữ con trỏ, lần sau gửi lại.

- [ ] **Step 1: Write failing tests** (`node --test test/ingest.test.mjs`, có FINE giả và ingest_service giả):
  - `ingest trả cùng jobKey cho cùng tin, không tạo tác vụ thứ hai`
  - `tệp 101 MB báo lỗi tiếng Việt ngay từ bước tải`
  - `vòng đẩy gửi manifest, từng phần, done theo thứ tự và mỗi body < 8 MB`
  - `FINE lỗi 503 giữa chừng: lần sau gửi tiếp từ phần chưa giao`
  - `link /o/ hết hạn, dùng lần hai, sai chữ ký đều trả 403`
  - `link /o/ của fineOwner khác không mở được tệp`
- [ ] **Step 2: Run** `node --test test/`. Expected: các test mới FAIL.
- [ ] **Step 3: Implement** `src/ingest.mjs`, rồi gắn vào `src/server.js` ngay sau `installNativeJobs`.
  - Bước tải: chạy `python3 fine-zalo-files/processor.py download-to` ghi vào `/originals/jobs/<jobKey>/source.bin`; xong thì ghi `request.json` và gọi `http://zalo-ingest-worker:8092/ingest/start`.
  - Thêm `app.get("/o/:token", ...)` ngoài `/api`.
- [ ] **Step 4: Run** `node --test test/`. Expected: PASS hết.
- [ ] **Step 5: Commit** `git commit -m "Gateway: endpoint ingest, đẩy kết quả sang FINE, link tải bản gốc ký HMAC"`

### Task A6: Docker, compose, README, phiên bản

**Files:**
- Modify: `docker-compose.yml`, `Dockerfile` (gateway có `/originals`), `fine-zalo-files/Dockerfile` (thêm `ingest_service.py` làm lệnh thay thế), `README.md`, `package.json`, `.env.example`

**Interfaces:**
- Produces:
  - Volume `fine-originals`: gắn vào `zalo-gateway` tại `/originals` (rw) và vào `zalo-ingest-worker` tại `/originals` (rw).
  - Service `zalo-ingest-worker`:
    - ảnh `ghcr.io/pegasus3009/fine-zalo-files:latest`, `command: ["python3","ingest_service.py"]`;
    - `read_only`, `user 65534`, `cap_drop ALL`, `mem_limit 1g`, `cpus 1`, `pids_limit 64`, tmpfs `/tmp` 256m;
    - chỉ mạng `files-internal`;
    - một service init chown `/originals` giống `zalo-file-jobs-init`.
  - Biến mới:
    - `ORIGINALS_SECRET` (bắt buộc, ít nhất 32 ký tự; dùng cho owner key và link);
    - `ORIGINALS_QUOTA_PER_OWNER=5368709120`, `ORIGINALS_MIN_FREE=5368709120`;
    - `FINE_INGEST_URL` (tùy chọn).
  - README mục "v1.16.0":
    - giới hạn mới;
    - nơi lưu bản gốc;
    - **volume `fine-originals` cần snapshot Hostinger định kỳ**;
    - cách đặt biến.

- [ ] **Step 1: Run** `docker compose config` với `.env.example`. Expected: hợp lệ, có `zalo-ingest-worker` và `fine-originals`.
- [ ] **Step 2: Run** `docker build -f fine-zalo-files/Dockerfile .` và `docker build .`. Expected: build xong. Nếu môi trường không có Docker thì ghi rõ "chưa build được tại chỗ, để CI build".
- [ ] **Step 3: Commit** `git commit -m "v1.16.0: worker ingest, volume bản gốc, tài liệu triển khai"`

---

## Phần B: repo `fine-ai` (nhánh `claude/zalo-tep-lon`; gộp vào `main` khi được phép)

### Task B1: Bảng tác vụ ingest

**Files:**
- Create: `drizzle/migrations/0183_zalo_ingest_jobs.sql`

**Interfaces:**
- Produces bảng `public.zalo_ingest_jobs`:
  - cột: `owner uuid`, `job_key text` (PK cùng owner), `connection_id text`, `msg_id text`, `thread_id text`, `bot_id text`, `file_name text`, `plan jsonb`, `state text` (`started|manifest|awaiting_confirm|done|failed|notified`), `manifest jsonb`, `parts_received jsonb default '{}'`, `summary text`, `progress_sent_at timestamptz`, `notified_at timestamptz`, `created_at`, `updated_at`;
  - RLS: chủ chỉ đọc hàng của mình; ghi chỉ qua service role.
- `fine_items` giữ nguyên cấu trúc. Bản gốc ghi vào `data.original = {sha256, size, mime, name}` và `data.originalStorage = "vps"`. Vì không đụng hàm hay trigger của `fine_items`, theo `AGENTS.md` không cần dry-run.
- Index biểu thức `fine_items ((data->'original'->>'sha256')) WHERE data ? 'original'`, theo `user_id`, để chống trùng.

- [ ] **Step 1: Write the SQL.** Đọc kỹ một lần mẫu ở `0182_*.sql` để theo đúng cách đặt `search_path` và RLS.
- [ ] **Step 2: Nhờ Lovable áp migration**, sau khi được chủ dự án cho phép, bằng `send_message`: "Apply drizzle/migrations/0183_zalo_ingest_jobs.sql as-is".
- [ ] **Step 3: Verify** bằng `query_database`: `select count(*) from zalo_ingest_jobs` trả 0, `\d` có đủ cột.
- [ ] **Step 4: Commit** `git commit -m "Bảng tác vụ lưu tệp lớn từ Zalo"`

### Task B2: Hiểu yêu cầu lưu

**Files:**
- Create: `src/lib/fine/zalo-save-plan.ts`, `src/lib/fine/zalo-save-plan.server.ts`
- Test: `src/test/zalo-save-plan.test.ts`

**Interfaces:**
- Produces:
  - `type ZaloSavePlan = { save: boolean; unzip: boolean; analyze: boolean; folder: string | null; classify: ("loai" | "co_quan" | "nam")[] | null }`
  - `zaloSavePlanFromText(text: string): ZaloSavePlan`, bản regex, dùng lại `zaloSaveRequested`, `zaloSaveLabel`, `zaloDocumentWorkRequested`.
  - `zaloSafeFolder(value: string): string | null`: chỉ nhận chữ, số, khoảng trắng, `-`, `_`, `/`; tối đa 3 cấp và 80 ký tự.
  - `zaloSavePlan(owner: string, text: string): Promise<ZaloSavePlan>`:
    - gọi `botAiText` tier `"quick"` với đầu ra JSON, **không trừ Token**;
    - JSON lỗi hoặc AI lỗi thì trả bản regex;
    - `folder` luôn đi qua `zaloSafeFolder`.
  - Quy tắc mặc định: ZIP kèm "lưu" thì `unzip=true`, trừ khi tin có "không giải nén".

- [ ] **Step 1: Write failing tests**, 20 câu mẫu, mỗi câu một kết quả mong đợi. Ví dụ:
  - "lưu @Fineai, nếu file zip thì lưu và giải nén" → `{save:true, unzip:true, folder:null, classify:null}`
  - "lưu vào thư mục Thu chi ngân sách" → folder "Thu chi ngân sách"
  - "lưu và phân loại theo năm" → classify `["nam"]`
  - "lưu, phân loại theo cơ quan rồi theo năm" → `["co_quan","nam"]`
  - "lưu vào ../../etc" → folder null
  - "lưu nhưng không giải nén" → unzip false
  - Test AI dùng `botAiText` giả: JSON hỏng thì quay về regex.
- [ ] **Step 2: Run** `bunx vitest run src/test/zalo-save-plan.test.ts`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Zalo: hiểu yêu cầu lưu, thư mục và phân loại"`

### Task B3: Nhận kết quả ingest và lưu vào Kho

**Files:**
- Create: `src/routes/api/public/fine/zalo-ingest.ts`, `src/lib/fine/zalo-ingest.server.ts`, `src/lib/fine/zalo-ingest.ts` (schema zod và hàm thuần)
- Test: `src/test/zalo-ingest.test.ts`

**Interfaces:**
- Consumes: `verifyZaloWebhook` (zalo-inbox.ts), bảng B1, `zaloTextDocument` (zalo-library.ts), `queueMcpMemory`.
- Produces:
  - `zaloIngestPayload`: zod union của `manifest`, `part`, `done`, khớp Task A5. Body tối đa 8 MB; route trả 413 khi vượt.
  - `receiveZaloIngest(db, payload): Promise<void>`: idempotent theo `job_key` và theo `parts_received[fileId] ⊇ n`.
  - `zaloOriginalDocument(input & {original, folder}) -> fine item`: như `zaloTextDocument`, thêm:
    - `originalStorage: "vps"`, `original`;
    - id là `zalo-o-<owner short>-<sha256[:24]>`, chủ yếu để chống trùng;
    - tài liệu dài hơn 500000 ký tự thì ghép các phần thành tài liệu "<tên> (phần k/n)", cùng `original`.
  - `zaloIngestSummary(job, results): string`: tin tổng kết gồm
    - "Đã lưu N tệp vào <thư mục>" và cây thư mục tối đa 15 dòng;
    - "Trùng: <tên> (đã có ở <thư mục>)";
    - "Lỗi: <tên>: <lý do>";
    - "Chưa giữ bản gốc: ..." khi `stored=false`;
    - link Kho khi không phải nhóm.
  - Khi nhận `done`: lưu tài liệu, phân loại (B4), đặt `state=done`, rồi gửi tin tổng kết đúng một lần, khóa bằng `notified_at` qua `update ... where notified_at is null returning`.
  - Gửi tin dùng cách gửi trả lời bot hiện có. Nếu không có hàm gửi dùng chung thì tách hàm gửi trong `zalo-assistant-runner.server.ts` ra.

- [ ] **Step 1: Write failing tests:**
  - `manifest rồi part rồi done tạo đúng số fine_items`
  - `gửi lại cùng part không tạo bản thứ hai`
  - `done đến hai lần chỉ gửi tin tổng kết một lần`
  - `sha256 đã có trong kho (không ở thùng rác) thì không tạo mới và tổng kết ghi đã có ở <thư mục>`
  - `sha256 chỉ có trong thùng rác thì tạo mới`
  - `failed vì MẬT gửi đúng câu lỗi, không tạo tài liệu`
  - `chữ ký sai trả 401, body 9 MB trả 413`
- [ ] **Step 2: Run** `bunx vitest run src/test/zalo-ingest.test.ts`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Zalo: nhận kết quả lưu tệp lớn, chống trùng, tin tổng kết"`

### Task B4: Phân loại có tính Token

**Files:**
- Create: `src/lib/fine/zalo-classify.server.ts`
- Test: `src/test/zalo-classify.test.ts`

**Interfaces:**
- Consumes: `botAiText`, cách trừ Token đang dùng cho đọc tệp (tìm trong `zalo-product-tasks.server.ts` quanh `zaloLargeFileConfirmation`).
- Produces:
  - `zaloClassify(owner, files: {fileId, name, head: string}[]) -> Promise<Record<fileId, {loai: string|null, co_quan: string|null, nam: string|null}>>`:
    - mỗi lô tối đa 50 tệp;
    - `head` = 3000 ký tự đầu;
    - prompt ghi rõ "chỉ điền khi thấy trong văn bản, không đoán";
    - `nam` phải khớp `/^(19|20)\d{2}$/`, sai thì null.
  - `zaloClassifiedFolder(base: string, order: string[], c) -> string`: thiếu giá trị thì dùng "Chưa rõ".
  - Từ 20 tệp trở lên mà có `classify`: trước khi chạy B3 lưu, đặt `state=awaiting_confirm` và gửi câu hỏi xác nhận gồm số tệp và Token ước tính. Chủ trả lời "đồng ý" thì chạy tiếp; trả lời khác hoặc quá 24 giờ thì lưu không phân loại.

- [ ] **Step 1: Write failing tests:**
  - `nam ngoài định dạng thành null`
  - `thiếu cơ quan thì đường dẫn có Chưa rõ`
  - `51 tệp gọi AI 2 lần`
  - `20 tệp có classify thì hỏi xác nhận, 19 tệp thì không`
- [ ] **Step 2: Run** `bunx vitest run src/test/zalo-classify.test.ts`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Zalo: phân loại tài liệu theo loại, cơ quan, năm"`

### Task B5: Nối vào bot, tin tiến độ, kéo dự phòng

**Files:**
- Modify: `src/lib/fine/zalo-assistant-runner.server.ts` (nhánh `saveRequested`, khoảng dòng 872)
- Create: `src/routes/api/public/jobs/fine-zalo-ingest.ts`
- Test: `src/test/zalo-ingest-runner.test.ts`

**Interfaces:**
- Consumes: `zaloSavePlan` (B2), `gateway(owner, method, path, body, timeout)` (zalo-gateway.server.ts), bảng B1.
- Produces:
  - Trong runner, khi `saveRequested` và chủ nick gửi, và tin (hoặc tin được trích dẫn) có tệp:
    - tính `plan`;
    - gọi `POST /api/connections/:id/ingest` với `fineOwner = owner` (owner sau khi đã ánh xạ khách thuê);
    - ghi `zalo_ingest_jobs`, trả "Em nhận rồi, đang lưu “<tên>”…", `tokens: 0`.
  - Người khác yêu cầu lưu: giữ câu hiện có "Chỉ Chủ nick đã xác minh mới được yêu cầu lưu file vào Kho FINE.".
  - Đường đọc và phân tích tệp cũ giữ nguyên.
  - Cron `fine-zalo-ingest`, dùng `authenticateCronRequest`, chạy mỗi phút:
    - tác vụ quá 60 giây chưa `done` và `progress_sent_at` null: gửi một tin "Đang lưu: đã đọc x/y tệp";
    - tác vụ quá 10 phút chưa `done`: gọi `GET .../ingest/:jobKey` và từng `part` còn thiếu, đưa vào `receiveZaloIngest`.
  - Lịch cron đặt bằng migration `0184_zalo_ingest_cron.sql`, theo mẫu cron đã có trong `drizzle/migrations`, và nhờ Lovable áp.

- [ ] **Step 1: Write failing tests:**
  - `chủ nick gửi ZIP 14 MB kèm "lưu" thì gọi ingest, không gọi prepareZaloAttachments`
  - `thành viên nhóm gửi "lưu" nhận câu chỉ chủ nick`
  - `cron gửi tin tiến độ đúng một lần`
  - `cron kéo phần còn thiếu khi quá 10 phút`
- [ ] **Step 2: Run** `bunx vitest run src/test/zalo-ingest-runner.test.ts`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `bunx vitest run`. Expected: toàn bộ PASS, không làm hỏng test Zalo cũ.
- [ ] **Step 5: Commit** `git commit -m "Zalo: lệnh lưu của chủ nick đi qua ingest, tin tiến độ và kéo dự phòng"`

### Task B6: Tải bản gốc, dung lượng, xóa vĩnh viễn

**Files:**
- Create: `src/lib/fine/fine-originals.functions.ts` (server functions)
- Modify: màn xem tài liệu trong `public/fine-app` hoặc component tài liệu (tìm nơi hiện `originalStorage`); trang Trợ lý Zalo (hiện dung lượng); hàm xóa vĩnh viễn `fine_items` (tìm theo "trash" / "purge" trong `src/lib/mcp` và `src/lib/fine`)
- Test: `src/test/fine-originals.test.ts`

**Interfaces:**
- Produces:
  - `fineOriginalLink({id})`: kiểm tra `fine_items.user_id = auth.uid()` và `data.originalStorage = "vps"`, gọi gateway `POST /api/originals/link`, trả `{url}`.
  - `fineOriginalUsage()`: trả `{bytes, files, quota}`.
  - Khi xóa vĩnh viễn một `fine_items` có `original`: nếu không còn `fine_items` nào khác cùng owner và cùng sha256 thì gọi `POST /api/originals/release`. Lỗi gateway không chặn việc xóa; ghi lại để cron thử lại.
  - Nút "Tải bản gốc" chỉ hiện khi `originalStorage = "vps"`.

- [ ] **Step 1: Write failing tests:**
  - `người khác gọi fineOriginalLink bị từ chối`
  - `xóa vĩnh viễn tài liệu cuối cùng gọi release đúng một lần`
  - `bỏ vào thùng rác không gọi release`
- [ ] **Step 2: Run** `bunx vitest run src/test/fine-originals.test.ts`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `bunx vitest run`. Expected: PASS.
- [ ] **Step 5: Commit** kèm `changelog.d/2026-12-14-zalo-tep-lon.md`: `git commit -m "Tải bản gốc từ VPS, dung lượng, dọn khi xóa vĩnh viễn"`

---

## Phần C: Triển khai và chạy thật (từng bước cần chủ dự án cho phép)

### Task C1: Triển khai và thử với `2110161.zip`

- [ ] **Step 1:** Đọc dung lượng đĩa VPS 2088577 (Hostinger, chỉ đọc), đặt `ORIGINALS_QUOTA_PER_OWNER` / `ORIGINALS_MIN_FREE` theo số thật, báo chủ dự án.
- [ ] **Step 2:** Mở PR gateway → CI build ảnh → khi được phép, merge.
- [ ] **Step 3:** Khi được phép, cập nhật biến môi trường (`ORIGINALS_SECRET`, `FINE_INGEST_URL`) và compose trên Hostinger, rồi redeploy.
  - Kiểm tra `/health` báo `1.16.0`.
  - `zalo-ingest-worker` khỏe.
- [ ] **Step 4:** Khi được phép, gộp nhánh `fine-ai` vào `main`, Lovable áp migration 0183 / 0184, rồi Publish.
- [ ] **Step 5:** Chủ nick gửi lại `2110161.zip` kèm "lưu vào thư mục Thu chi ngân sách, phân loại theo năm". Expected:
  - tin "đang lưu";
  - tin tổng kết có 9 tệp và cây thư mục theo năm;
  - nút "Tải bản gốc" mở đúng tệp;
  - gửi lại lần hai thì báo trùng.
