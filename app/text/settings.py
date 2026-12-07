import os


def _int(name, default):
    value = os.environ.get(name)
    return int(value) if value not in (None, "") else default


def _float(name, default):
    value = os.environ.get(name)
    return float(value) if value not in (None, "") else default


class Config:
    """Cấu hình luồng prompt -> lịch (biến môi trường). Port / debug của server: xem app/main.py."""
    # Model chuyển câu -> JSON v2 (VKU-Schedule-TRAIN-MODEL, repo Hugging Face)
    MODEL_ID = os.environ.get("MODEL_ID", "conanWinner/vku-schedule-qwen3-0.6b")
    HF_TOKEN = os.environ.get("HF_TOKEN") or None
    DEVICE = os.environ.get("DEVICE") or None              # mặc định: cuda nếu có, không thì cpu
    MAX_NEW_TOKENS = _int("MAX_NEW_TOKENS", None)          # mặc định: 640 (Qwen) / 800 (ViT5)
    # Kiểu số của trọng số: float32 | bfloat16 | float16. Mặc định: float16 trên cuda, float32 trên cpu.
    # bfloat16 trên cpu dùng nửa RAM so với float32 (Qwen3-0.6B: ~1,2 GB thay vì ~2,4 GB).
    MODEL_DTYPE = os.environ.get("MODEL_DTYPE") or None

    # Các service trong luồng xếp lịch
    GUARDRAILS_URL = os.environ.get("GUARDRAILS_URL", "http://guardrails:8002").rstrip("/")
    # Model SA được gộp vào Review Service (POST /predict)
    SA_MODEL_URL = os.environ.get("SA_MODEL_URL", "http://review-service:8083").rstrip("/")
    REVIEW_SERVICE_URL = os.environ.get("REVIEW_SERVICE_URL", "http://review-service:8083").rstrip("/")
    # Solver v2 chạy trong cùng process (app/api/v2/schedule_api._solve)
    SCHEDULER_ALGORITHM = os.environ.get("SCHEDULER_ALGORITHM", "cpsat")
    SCHEDULE_K = _int("SCHEDULE_K", 5)
    SCHEDULER_TIME_LIMIT = _float("SCHEDULER_TIME_LIMIT", 10.0)

    # Timeout (giây) khi gọi service khác (solver bị chặn bởi SCHEDULER_TIME_LIMIT)
    GUARDRAILS_TIMEOUT = _float("GUARDRAILS_TIMEOUT", 15.0)
    SA_TIMEOUT = _float("SA_TIMEOUT", 10.0)
    REVIEW_TIMEOUT = _float("REVIEW_TIMEOUT", 10.0)

    # Tổng thời gian cho một lần chạy luồng xếp lịch (job: tính từ lúc job bắt đầu chạy, không tính lúc chờ trong
    # hàng). Hết giờ trước bước solver -> 503 deadline_exceeded. Bước sau chỉ được dùng phần thời gian còn lại.
    REQUEST_BUDGET = _float("REQUEST_BUDGET", 170.0)
    # Model chỉ chạy 1 câu một lúc: chờ lượt quá lâu thì trả 503 "đang bận"
    MODEL_QUEUE_TIMEOUT = _float("MODEL_QUEUE_TIMEOUT", 60.0)

    # Job xếp lịch chạy nền (POST /api/scheduling/jobs) và lịch sử các lần gọi, trong university_db.
    # 1 worker: job chạy lần lượt theo thứ tự gửi (model chỉ chạy 1 câu một lúc, solver CP-SAT dùng 4 luồng).
    JOB_WORKERS = _int("JOB_WORKERS", 1)
    JOBS_COLLECTION = os.environ.get("JOBS_COLLECTION") or "scheduling_jobs"
