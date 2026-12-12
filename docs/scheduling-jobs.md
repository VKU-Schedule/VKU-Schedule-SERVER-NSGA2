# Job xếp lịch bất đồng bộ và lịch sử các lần gọi

Xếp lịch từ prompt mất vài giây tới vài chục giây (model Qwen GGUF chạy CPU bằng llama.cpp, mỗi lần một câu) nên FE không giữ kết nối chờ nữa:

1. FE gửi `POST /api/scheduling/jobs` và nhận ngay `202 {id, ...}`.
2. Job chạy nền trong Scheduling Service.
3. FE poll `GET /api/scheduling/jobs/{id}` tới khi `status` là `succeeded` hoặc `failed`.

Mỗi job được lưu lại cùng prompt, môn, pinned, trạng thái, kết quả hoặc lỗi. Đây chính là lịch sử cho trang "Lịch sử xếp lịch": Student FE xem job của mình, Admin FE xem mọi job.

Code: `app/jobs/` (`store.py`, `runner.py`, `routes.py`). Test: `tests/jobs/`.

## API

Gateway gắn `X-User-Id`, `X-User-Role` và `X-User-Email` (lấy từ JWT). Service tin các header này, giống các backend khác.

| Route | Quyền (gateway) | Kết quả |
|---|---|---|
| `POST /api/scheduling/jobs` | STUDENT | `202 {id, type, status: "queued", position, created_at}` |
| `GET /api/scheduling/jobs?page=0&size=20` | STUDENT | `{items: [JobSummary], total, page, size}`, chỉ job của `X-User-Id`, mới nhất trước |
| `GET /api/scheduling/jobs/{id}` | STUDENT | `Job`; job của người khác → 404 |
| `GET /api/admin/scheduling/jobs?page&size&status&type&user` | ADMIN | như trên, lấy mọi job; `user` là chuỗi con (không phân biệt hoa thường) của email hoặc id |
| `GET /api/admin/scheduling/jobs/{id}` | ADMIN | `Job` |

Route admin còn tự kiểm tra `X-User-Role == ADMIN` (403 nếu không phải). Thiếu `X-User-Id` → 401. `size` tối đa 100.

**Body của `POST`** giống body của route đồng bộ, thêm trường `type`:

```json
{"type": "schedule", "courses": [{"name": "Cơ sở dữ liệu"}], "prompt": "Em không học thứ 7",
 "use_reviews": true, "weights": {"teacher": 8, "gap_periods": 3}}
{"type": "reschedule", "courses": [...], "prompt": "...", "pinned": [{"course": "Cơ sở dữ liệu", "class_index": "5"}],
 "preferences": {"version": "2.0", "constraints": [...]}}
```

- Body được kiểm tra ngay khi gửi, chưa vào hàng chờ: sai thì 400 với thông báo như route đồng bộ (`normalize_courses`, `normalize_pinned`). Phải có `prompt` không rỗng, trừ job `reschedule` đã có `preferences`.
- `preferences` chỉ dùng cho `reschedule`. Có thể gửi object hoặc chuỗi JSON.
- `use_reviews` (bool, mặc định `true`, cả hai loại job): lọc giảng viên theo đánh giá. `true` → như trước, gọi SA `/predict` và Review `lecturer-stats` khi tài liệu có `review`. `false` → không gọi hai service đó (không có bước `sa` / `review_stats`), các ràng buộc `review` vào `unsupported` với lý do "Không áp dụng: bạn đã tắt lọc theo đánh giá (Review Service)", `result.pipeline.review = {enabled: false, skipped: n}`.
- `weights` (object, tuỳ chọn): trọng số CP-SAT cho lần chạy này, `{khoá: số nguyên 1–10}` thay trọng số cơ sở trong `app/scheduling/vocab.py` (json_v2/design.md mục 6.5). Khoá nhận: các thuộc tính có trọng số (`teacher`, `review`, `class_group`, `day`, `start_period`, `end_period`, `start_time`, `end_time`, `session`, `periods`, `language`, `duration`, `area`, `room`), các chỉ số của `limit` (`subjects_per_day`, `subjects_per_session`, `periods_per_day`, `study_days`, `gap_periods`, `consecutive_periods`) và `relation`. Khoá lạ / giá trị sai → 400. `high` vẫn ×2, `must` vẫn là ràng buộc cứng. Student FE chỉ gửi các khoá khác mặc định.

**JobSummary** gồm các trường:
- `id`, `type`
- `status`: `queued` | `running` | `succeeded` | `failed`
- `step`: bước đang chạy, `guardrail` | `parse` | `sa` | `review_stats` | `scheduler`
- `position`: số job phải xong trước nó, chỉ có khi `queued`
- `courses`, `prompt`
- `created_at`, `started_at`, `finished_at`: ISO-8601 UTC dạng `...Z`
- `elapsed_ms`, `schedule_count`
- `use_reviews` (job cũ chưa có field này → `true`), `weights` (`null` = mặc định)
- `error`: `{status, code, message}` hoặc `null`

Route admin có thêm `user_id` và `user_email`.

**Job** = JobSummary + `pinned`, `preferences_given`, `result`, `error.body`:
- `result` (khi `succeeded`): đúng response của route đồng bộ, gồm `version, schedules, constraints, unsupported, warnings, infeasible, meta, prompt, parsed_prompt, pipeline`.
- `error.body` (khi `failed`): body lỗi đúng như route đồng bộ, ví dụ `{"error": "prompt_blocked", "message", "suggestion", "issues"}`.
- `error.status` là status HTTP mà route đồng bộ sẽ trả.

**Các giá trị `error.code`:**
- Lấy từ `body.error`: `prompt_blocked`, `parse_failed` (422); `model_not_loaded`, `model_busy`, `deadline_exceeded` (503).
- `bad_request`: solver từ chối body (400).
- `upstream_error`: lỗi Mongo / solver (502).
- `internal_error`: lỗi không lường trước (500).
- `interrupted`: service khởi động lại khi job đang chạy (503).

## Vòng đời

```
POST -> queued --(worker)--> running (step: guardrail -> parse -> sa -> review_stats -> scheduler) -> succeeded | failed
```

- **Worker:** `ThreadPoolExecutor(JOB_WORKERS)`, mặc định 1. Job chạy lần lượt theo thứ tự gửi, nên không job nào phải chờ khoá model (khó bị `model_busy`) và `position` phản ánh đúng hàng chờ. Muốn tăng lên thì lưu ý solver CP-SAT dùng 4 luồng mỗi job.
- **Ngân sách thời gian:** `REQUEST_BUDGET` (170 s) tính từ lúc job **bắt đầu chạy**; thời gian nằm trong hàng chờ không tính.
- **Request id:** worker chạy trong `app.app_context()` và mang `X-Request-Id` của request đã tạo job (`use_request_id` trong `app/text/request_id.py`). Log của job và các lời gọi tới Guardrail / SA / Review vẫn có cùng id, grep một lần là thấy cả request.
- **Khởi động lại** (`main()` → `JobStore.recover()`):
  - Job `running` chuyển sang `failed` với `interrupted`.
  - Job `queued` được đưa lại vào hàng chờ theo thứ tự tạo.
- **Route đồng bộ:** `POST /api/scheduling/schedule|reschedule` vẫn còn để debug, nhưng không ghi lịch sử và gateway không mở ra ngoài, giống `/api/scheduling/parse`.

## Lưu trữ

Collection `university_db.<JOBS_COLLECTION>`, mặc định `scheduling_jobs`.

Mỗi document gồm:
- `_id` (uuid hex), `user_id`, `user_email`, `type`, `status`, `step`
- `courses`, `prompt`, `pinned`, `preferences`, `preferences_given`, `request_id`
- `created_at`, `seq` (thứ tự gửi, ns), `started_at`, `finished_at`, `elapsed_ms`, `schedule_count`
- `result`, `error`

Index: `(user_id, created_at -1)`, `(created_at -1)`, `(status, seq)`. Tạo bằng `ensure_indexes()` lúc khởi động.

Số nguyên vượt 64 bit, ví dụ `meta.search_space` khi chọn nhiều môn đông lớp, được lưu thành float (`bson_safe`). Hiện chưa tự xoá job cũ.

## Env

| Env | Mặc định | Ý nghĩa |
|---|---|---|
| `JOB_WORKERS` | 1 | số job chạy cùng lúc |
| `JOBS_COLLECTION` | `scheduling_jobs` | collection lưu job / lịch sử |
