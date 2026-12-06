"""Job xếp lịch bất đồng bộ và lịch sử các lần gọi.

Sinh viên (gateway: role STUDENT, gắn X-User-Id / X-User-Email):
    POST /api/scheduling/jobs          gửi yêu cầu -> 202 {id, ...}; job chạy nền
    GET  /api/scheduling/jobs          lịch sử của chính mình (phân trang)
    GET  /api/scheduling/jobs/<id>     trạng thái / kết quả (FE poll)
Admin (gateway: role ADMIN):
    GET  /api/admin/scheduling/jobs        mọi job, lọc theo status / type / user
    GET  /api/admin/scheduling/jobs/<id>
Chi tiết: docs/scheduling-jobs.md
"""
import json

from flask import Blueprint, current_app, jsonify, request

from app.jobs.store import STATUSES, TYPES, to_json
from app.text.pipeline import PipelineError, normalize_courses, normalize_pinned, normalize_use_reviews, normalize_weights
from app.text.request_id import current_request_id

jobs_bp = Blueprint("jobs", __name__)

_MAX_SIZE = 100


class ApiError(Exception):
    def __init__(self, status, error, message=None):
        super().__init__(error)
        self.status = status
        self.body = {"error": error, **({"message": message} if message else {})}


@jobs_bp.errorhandler(ApiError)
def _api_error(exc):
    return jsonify(exc.body), exc.status


@jobs_bp.errorhandler(PipelineError)
def _pipeline_error(exc):
    return jsonify(exc.body), exc.status


def _store():
    store = getattr(current_app, "job_store", None)
    if store is None:
        raise ApiError(503, "jobs_unavailable", "Chưa cấu hình nơi lưu job xếp lịch")
    return store


def _user_id():
    user_id = (request.headers.get("X-User-Id") or "").strip()
    if not user_id:
        raise ApiError(401, "unauthorized", "Thiếu X-User-Id")
    return user_id


def _require_admin():
    _user_id()
    if (request.headers.get("X-User-Role") or "").upper() != "ADMIN":
        raise ApiError(403, "forbidden", "Chỉ admin được xem lịch sử của mọi sinh viên")


def _paging():
    try:
        page = max(0, int(request.args.get("page", 0)))
        size = min(_MAX_SIZE, max(1, int(request.args.get("size", 20))))
    except ValueError:
        raise ApiError(400, "'page' và 'size' phải là số nguyên")
    return page, size


def _preferences(raw):
    if isinstance(raw, str):
        if not raw.strip():
            return None
        try:
            raw = json.loads(raw)
        except ValueError:
            raise ApiError(400, "'preferences' không phải JSON hợp lệ")
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        raise ApiError(400, "'preferences' phải là JSON object")
    return raw


def _list(store, *, admin, **criteria):
    page, size = _paging()
    items, total = store.list(page=page, size=size, **criteria)
    return jsonify({"items": [to_json(store, job, admin=admin) for job in items],
                    "total": total, "page": page, "size": size})


@jobs_bp.route("/api/scheduling/jobs", methods=["POST"])
def submit_job():
    """
    Gửi yêu cầu xếp lịch (mới hoặc xếp lại); job chạy nền, FE poll GET /api/scheduling/jobs/{id}
    ---
    tags:
      - Scheduling jobs
    parameters:
      - in: header
        name: X-User-Id
        type: string
        required: true
      - in: header
        name: X-User-Email
        type: string
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [courses]
          properties:
            type:
              type: string
              enum: [schedule, reschedule]
              default: schedule
            courses:
              type: array
              items:
                type: object
                properties:
                  name: {type: string}
                  sub_topic: {type: string}
              example:
                - name: "Cơ sở dữ liệu"
                - name: "Kiến trúc máy tính"
            prompt:
              type: string
              example: "Em muốn học buổi sáng, không học thứ 7"
            pinned:
              type: array
              description: "Chỉ khi type = reschedule: lớp đăng ký thành công {course, class_index}"
              items:
                type: object
            preferences:
              type: object
              description: "Chỉ khi type = reschedule: parsed_prompt đã lưu (bỏ qua Guardrail và model)"
            use_reviews:
              type: boolean
              default: true
              description: "Lọc giảng viên theo đánh giá (gọi SA + Review Service khi tài liệu có review). false = không gọi; ràng buộc review vào unsupported"
            weights:
              type: object
              description: "Trọng số CP-SAT cho lần chạy này {khoá: 1–10}, thay trọng số cơ sở của vocab.py; chỉ gửi khoá khác mặc định"
              additionalProperties:
                type: integer
                minimum: 1
                maximum: 10
              example: {teacher: 8, gap_periods: 3}
    responses:
      202:
        description: "{id, type, status: queued, position, created_at}"
      400:
        description: Body sai (cùng thông báo như route đồng bộ)
      401:
        description: Thiếu X-User-Id
    """
    user_id = _user_id()
    store = _store()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "Body phải là JSON object")
    job_type = data.get("type") or "schedule"
    if job_type not in TYPES:
        raise ApiError(400, "'type' phải là 'schedule' hoặc 'reschedule'")
    reschedule = job_type == "reschedule"
    courses = normalize_courses(data.get("courses"))
    pinned = normalize_pinned(data.get("pinned") or []) if reschedule else None
    preferences = _preferences(data.get("preferences")) if reschedule else None
    prompt = data.get("prompt") if isinstance(data.get("prompt"), str) else ""
    if preferences is None and not prompt.strip():
        raise ApiError(400, "Thiếu 'prompt'")
    use_reviews = normalize_use_reviews(data.get("use_reviews"))
    weights = normalize_weights(data.get("weights"))

    job = store.create(user_id=user_id, user_email=(request.headers.get("X-User-Email") or "").strip() or None,
                       job_type=job_type, courses=courses, prompt=prompt, pinned=pinned, preferences=preferences,
                       use_reviews=use_reviews, weights=weights, request_id=current_request_id())
    body = {"id": job["_id"], "type": job_type, "status": job["status"],
            "position": store.queue_position(job), "created_at": to_json(store, job)["created_at"]}
    current_app.logger.info("job %s queued (%s, %d courses, position %d)", job["_id"], job_type, len(courses),
                            body["position"])
    current_app.job_runner.submit(job["_id"])
    return jsonify(body), 202


@jobs_bp.route("/api/scheduling/jobs", methods=["GET"])
def list_my_jobs():
    """
    Lịch sử xếp lịch của sinh viên đang đăng nhập (mới nhất trước)
    ---
    tags:
      - Scheduling jobs
    parameters:
      - {in: header, name: X-User-Id, type: string, required: true}
      - {in: query, name: page, type: integer, default: 0}
      - {in: query, name: size, type: integer, default: 20}
    responses:
      200:
        description: "{items: [JobSummary], total, page, size}"
    """
    user_id = _user_id()
    return _list(_store(), admin=False, user_id=user_id)


@jobs_bp.route("/api/scheduling/jobs/<job_id>", methods=["GET"])
def get_my_job(job_id):
    """
    Trạng thái và kết quả một job của sinh viên (job của người khác -> 404)
    ---
    tags:
      - Scheduling jobs
    parameters:
      - {in: header, name: X-User-Id, type: string, required: true}
      - {in: path, name: job_id, type: string, required: true}
    responses:
      200:
        description: "Job: JobSummary + pinned, preferences_given, result (response xếp lịch), error.body"
      404:
        description: Không có job
    """
    user_id = _user_id()
    store = _store()
    job = store.get(job_id, user_id=user_id)
    if job is None:
        raise ApiError(404, "not_found", "Không tìm thấy lần xếp lịch này")
    return jsonify(to_json(store, job, detail=True))


@jobs_bp.route("/api/admin/scheduling/jobs", methods=["GET"])
def list_all_jobs():
    """
    Admin: mọi lần xếp lịch (mới nhất trước)
    ---
    tags:
      - Scheduling jobs
    parameters:
      - {in: header, name: X-User-Id, type: string, required: true}
      - {in: header, name: X-User-Role, type: string, required: true, default: ADMIN}
      - {in: query, name: page, type: integer, default: 0}
      - {in: query, name: size, type: integer, default: 20}
      - {in: query, name: status, type: string, enum: [queued, running, succeeded, failed]}
      - {in: query, name: type, type: string, enum: [schedule, reschedule]}
      - {in: query, name: user, type: string, description: "Chuỗi con của email hoặc id sinh viên"}
    responses:
      200:
        description: "{items: [JobSummary + user_id, user_email], total, page, size}"
      403:
        description: Không phải admin
    """
    _require_admin()
    status = request.args.get("status") or None
    job_type = request.args.get("type") or None
    if status and status not in STATUSES:
        raise ApiError(400, f"'status' phải là một trong {', '.join(STATUSES)}")
    if job_type and job_type not in TYPES:
        raise ApiError(400, "'type' phải là 'schedule' hoặc 'reschedule'")
    user = (request.args.get("user") or "").strip() or None
    return _list(_store(), admin=True, status=status, job_type=job_type, user=user)


@jobs_bp.route("/api/admin/scheduling/jobs/<job_id>", methods=["GET"])
def get_any_job(job_id):
    """
    Admin: chi tiết một lần xếp lịch
    ---
    tags:
      - Scheduling jobs
    parameters:
      - {in: header, name: X-User-Id, type: string, required: true}
      - {in: header, name: X-User-Role, type: string, required: true, default: ADMIN}
      - {in: path, name: job_id, type: string, required: true}
    responses:
      200:
        description: "Job + user_id, user_email"
      404:
        description: Không có job
    """
    _require_admin()
    store = _store()
    job = store.get(job_id)
    if job is None:
        raise ApiError(404, "not_found", "Không tìm thấy lần xếp lịch này")
    return jsonify(to_json(store, job, detail=True, admin=True))
