"""Job xếp lịch trong Mongo (`university_db.<JOBS_COLLECTION>`, mặc định `scheduling_jobs`).

Mỗi lần sinh viên gửi yêu cầu xếp lịch là một job; job cũng là bản ghi lịch sử (prompt, môn, kết quả hoặc lỗi)
cho trang "Lịch sử xếp lịch" của Student FE và Admin FE. Vòng đời: queued -> running -> succeeded | failed.
Không import pymongo (tests chạy với mongomock, requirements-dev.txt không có pymongo).
"""
import re
import threading
import time
import uuid
from datetime import datetime, timezone

QUEUED, RUNNING, SUCCEEDED, FAILED = "queued", "running", "succeeded", "failed"
STATUSES = (QUEUED, RUNNING, SUCCEEDED, FAILED)
TYPES = ("schedule", "reschedule")

_ASC, _DESC = 1, -1
_INT64_MAX = 2 ** 63 - 1
# Field chỉ dùng nội bộ hoặc chỉ có ở trang chi tiết: không đọc khi lấy danh sách
_LIST_PROJECTION = {"result": 0, "preferences": 0}
_CODE = re.compile(r"[a-z][a-z0-9_]*")


def now():
    """UTC naive, làm tròn xuống mili giây: giống giá trị Mongo trả về, để so sánh `created_at` nhất quán."""
    value = datetime.now(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


_seq_lock = threading.Lock()
_last_seq = 0


def next_seq():
    """Thứ tự gửi job (ns, tăng chặt trong một process): hai job tạo cùng mili giây vẫn có thứ tự rõ ràng."""
    global _last_seq
    with _seq_lock:
        _last_seq = max(time.time_ns(), _last_seq + 1)
        return _last_seq


def iso(value):
    """datetime (Mongo trả naive UTC) -> '2026-12-04T08:15:30.123Z'."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat(timespec="milliseconds") + "Z"


def bson_safe(value):
    """BSON chỉ có số nguyên 64 bit: số quá lớn (vd. meta.search_space) chuyển sang float."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if -_INT64_MAX - 1 <= value <= _INT64_MAX else float(value)
    if isinstance(value, dict):
        return {key: bson_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [bson_safe(item) for item in value]
    return value


def error_info(status, body):
    """{status, code, message, body} từ status + body lỗi (cùng body mà route đồng bộ trả về)."""
    body = body if isinstance(body, dict) else {"error": str(body)}
    raw = body.get("error")
    if isinstance(raw, str) and _CODE.fullmatch(raw):
        code, message = raw, body.get("message") or body.get("details")
    else:
        code = {400: "bad_request", 502: "upstream_error"}.get(status, f"http_{status}")
        message = body.get("message") or raw or body.get("details")
    return {"status": status, "code": code, "message": message, "body": body}


class JobStore:
    def __init__(self, collection):
        self.collection = collection

    def ensure_indexes(self):
        self.collection.create_index([("user_id", _ASC), ("created_at", _DESC)])
        self.collection.create_index([("created_at", _DESC)])
        self.collection.create_index([("status", _ASC), ("seq", _ASC)])

    # ------------------------------------------------------------------ ghi
    def create(self, *, user_id, user_email, job_type, courses, prompt, pinned, preferences, request_id,
               use_reviews=True, weights=None):
        job = {
            "_id": uuid.uuid4().hex,
            "user_id": user_id,
            "user_email": user_email,
            "type": job_type,
            "status": QUEUED,
            "step": None,
            "courses": courses,
            "prompt": prompt,
            "pinned": pinned,
            "preferences": preferences,
            "preferences_given": bool(preferences),
            "use_reviews": use_reviews,
            "weights": weights or None,
            "request_id": request_id,
            "created_at": now(),
            "seq": next_seq(),
            "started_at": None,
            "finished_at": None,
            "elapsed_ms": None,
            "schedule_count": None,
            "error": None,
        }
        self.collection.insert_one(bson_safe(job))
        return job

    def mark_running(self, job_id):
        """queued -> running; False nếu job không còn ở queued (đã chạy / đã bị đánh dấu lỗi)."""
        result = self.collection.update_one({"_id": job_id, "status": QUEUED},
                                            {"$set": {"status": RUNNING, "started_at": now()}})
        return result.modified_count == 1

    def set_step(self, job_id, step):
        self.collection.update_one({"_id": job_id, "status": RUNNING}, {"$set": {"step": step}})

    def finish_ok(self, job_id, result, elapsed_ms):
        self.collection.update_one({"_id": job_id}, {"$set": bson_safe({
            "status": SUCCEEDED, "step": None, "finished_at": now(), "elapsed_ms": elapsed_ms,
            "schedule_count": len(result.get("schedules") or []), "result": result,
        })})

    def finish_error(self, job_id, status, body, elapsed_ms=None):
        self.collection.update_one({"_id": job_id}, {"$set": bson_safe({
            "status": FAILED, "step": None, "finished_at": now(), "elapsed_ms": elapsed_ms,
            "error": error_info(status, body),
        })})

    def recover(self):
        """Lúc khởi động: job đang chạy dở -> failed (interrupted); trả về các job còn queued (cũ trước)."""
        self.collection.update_many({"status": RUNNING}, {"$set": {
            "status": FAILED, "step": None, "finished_at": now(),
            "error": error_info(503, {"error": "interrupted",
                                      "message": "Dịch vụ xếp lịch khởi động lại khi đang xử lý, vui lòng thử lại"}),
        }})
        return list(self.collection.find({"status": QUEUED}, {"_id": 1}).sort("seq", _ASC))

    # ------------------------------------------------------------------ đọc
    def get(self, job_id, user_id=None):
        criteria = {"_id": job_id}
        if user_id is not None:
            criteria["user_id"] = user_id
        return self.collection.find_one(criteria)

    def list(self, *, user_id=None, status=None, job_type=None, user=None, page=0, size=20):
        criteria = {}
        if user_id is not None:
            criteria["user_id"] = user_id
        if status:
            criteria["status"] = status
        if job_type:
            criteria["type"] = job_type
        if user:
            pattern = {"$regex": re.escape(user), "$options": "i"}
            criteria["$or"] = [{"user_email": pattern}, {"user_id": pattern}]
        total = self.collection.count_documents(criteria)
        cursor = (self.collection.find(criteria, _LIST_PROJECTION)
                  .sort([("created_at", _DESC), ("seq", _DESC)]).skip(page * size).limit(size))
        return list(cursor), total

    def queue_position(self, job):
        """Số job phải xong trước job này: job queued tạo trước nó + job đang chạy."""
        ahead = self.collection.count_documents({"status": QUEUED, "seq": {"$lt": job["seq"]}})
        return ahead + self.collection.count_documents({"status": RUNNING})


def to_json(store, job, *, detail=False, admin=False):
    """Job trong Mongo -> JSON của API (JobSummary, hoặc Job khi detail)."""
    error = job.get("error")
    out = {
        "id": job["_id"],
        "type": job.get("type"),
        "status": job.get("status"),
        "step": job.get("step"),
        "position": store.queue_position(job) if job.get("status") == QUEUED else None,
        "courses": job.get("courses") or [],
        "prompt": job.get("prompt") or "",
        "created_at": iso(job.get("created_at")),
        "started_at": iso(job.get("started_at")),
        "finished_at": iso(job.get("finished_at")),
        "elapsed_ms": job.get("elapsed_ms"),
        "schedule_count": job.get("schedule_count"),
        "use_reviews": job.get("use_reviews", True) is not False,
        "weights": job.get("weights") or None,
        "error": {key: error.get(key) for key in ("status", "code", "message")} if error else None,
    }
    if admin:
        out["user_id"] = job.get("user_id")
        out["user_email"] = job.get("user_email")
    if detail:
        out["pinned"] = job.get("pinned")
        out["preferences_given"] = bool(job.get("preferences_given"))
        out["result"] = job.get("result")
        if error:
            out["error"]["body"] = error.get("body")
    return out
