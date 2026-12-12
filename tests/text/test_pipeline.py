"""Luồng prompt -> lịch (app/text) với model giả và service giả (không cần torch, không cần mạng, không cần Mongo).
Chép từ VKU-Schudule-MODEL tests/test_pipeline.py; solver giờ chạy trong cùng process."""
import copy
import filecmp
from dataclasses import asdict
from pathlib import Path

import pytest

from app.config.collections import CLASSES_COLLECTION
from app.main import create_app
from app.model.Class_Info import ClassInfo
from app.text.clients import SchedulerRejected, ServiceClients, UpstreamError
from app.text.llm.parser import ModelBusy
from app.text.llm.postprocess import SCHEMA_PATH, repair
from app.text.pipeline import salvage
from app.text.settings import Config

ROOT = Path(__file__).resolve().parents[2]

COURSES = [{"name": "Cơ sở dữ liệu"}, {"name": "Kiến trúc máy tính", "sub_topic": "null"}]
REVIEW_DOC = {"version": "2.0", "constraints": [
    {"avoid": {"day": "thứ 7"}},
    {"prefer": {"review": {"phrase": "giảng viên dạy dễ hiểu"}}},
    {"avoid": {"review": {"phrase": "giảng viên dạy dễ hiểu"}}, "scope": {"course": "Cơ sở dữ liệu"}},
]}


def _cls(course, index, teacher, day, periods):
    return asdict(ClassInfo(course, index, "Tiếng Việt", "IT", "", teacher, day, periods, "K", "A101", 60))


CLASS_DOCS = [
    _cls("Cơ sở dữ liệu", "1", "Lê Tân", "Thứ Hai", [1, 2, 3]),
    _cls("Cơ sở dữ liệu", "2", "Nguyễn Văn A", "Thứ Bảy", [1, 2, 3]),
    _cls("Cơ sở dữ liệu", "3", "Trần Thị B", "Thứ Ba", [6, 7, 8]),
    _cls("Kiến trúc máy tính", "1", "Phạm C", "Thứ Hai", [1, 2]),
    _cls("Kiến trúc máy tính", "2", "Hồ D", "Thứ Tư", [3, 4]),
]


class FakeCollection:
    """Như Mongo: projection toàn 0 là loại trừ field."""

    def __init__(self, docs):
        self.docs = docs

    def find(self, criteria, projection=None):
        excluded = {key for key, value in (projection or {}).items() if not value}
        for doc in self.docs:
            if all(doc.get(key) == value for key, value in criteria.items()):
                yield {key: value for key, value in doc.items() if key not in excluded}


class BrokenCollection:
    def find(self, criteria, projection=None):
        raise ConnectionError("mongo down")


def fake_db(docs=CLASS_DOCS):
    return {CLASSES_COLLECTION: FakeCollection(docs)}


class FakeParser:
    model_id = "fake/model"
    loaded = True

    def __init__(self, doc=None, ok=True, raw=""):
        self.doc, self.ok, self.calls, self.raw = doc, ok, [], raw

    def parse(self, sentence, wait=None):
        self.calls.append(sentence)
        self.wait = wait
        if isinstance(self.doc, Exception):
            raise self.doc
        return {"ok": self.ok, "doc": copy.deepcopy(self.doc) if self.ok else None, "steps": ["greedy"] + ([] if self.ok else ["schema_invalid"]),
                "raw": self.raw, "seconds": 0.1}


class FakeClients:
    def __init__(self, guardrail=None, sa_error=False, review_error=False, scheduler_error=None):
        self.guardrail = guardrail or {"is_valid": True, "severity": "ok"}
        self.sa_error, self.review_error, self.scheduler_error = sa_error, review_error, scheduler_error
        self.calls = {"guardrail": 0, "sa": [], "review": [], "schedule": []}
        self.timeouts = {}

    def validate_prompt(self, prompt, timeout=None):
        self.timeouts["guardrail"] = timeout
        self.calls["guardrail"] += 1
        if isinstance(self.guardrail, Exception):
            raise self.guardrail
        return self.guardrail

    def predict_sentiment(self, text, timeout=None):
        self.timeouts["sa"] = timeout
        self.calls["sa"].append(text)
        if self.sa_error:
            raise UpstreamError("sa", "không kết nối được")
        return {"sentiment": "positive", "aspect": "ky_nang_giang_day"}

    def review_stats(self, subjects, timeout=None):
        self.timeouts["review"] = timeout
        self.calls["review"].append(subjects)
        if self.review_error:
            raise UpstreamError("review", "HTTP 500")
        return [{"subject": "Cơ sở dữ liệu", "lecturer": "Lê Tân", "aspect": "ky_nang_giang_day",
                 "positive": 3, "negative": 0, "total": 3}]

    def schedule(self, body, reschedule=False, timeout=None):
        self.timeouts["schedule"] = timeout
        self.calls["schedule"].append((body, reschedule))
        if self.scheduler_error:
            raise self.scheduler_error
        return {"version": "2.0", "schedules": [], "warnings": ["từ scheduler"], "meta": {"algorithm": body["algorithm"]}}


def client_for(parser, clients, db=None):
    return create_app(parser=parser, clients=clients, db=db).test_client()


def test_schedule_runs_every_step_and_fills_reviews():
    parser, clients = FakeParser(REVIEW_DOC), FakeClients()
    response = client_for(parser, clients).post("/api/scheduling/schedule",
                                                json={"courses": COURSES, "prompt": "Em không học thứ 7"})
    assert response.status_code == 200
    data = response.get_json()
    assert clients.calls["guardrail"] == 1 and parser.calls == ["Em không học thứ 7"]
    assert clients.calls["sa"] == ["giảng viên dạy dễ hiểu"]          # cache theo phrase
    body, reschedule = clients.calls["schedule"][0]
    assert reschedule is False
    assert body["courses"] == [{"name": "Cơ sở dữ liệu"}, {"name": "Kiến trúc máy tính"}]   # "null" bị bỏ
    assert body["algorithm"] == Config.SCHEDULER_ALGORITHM == "cpsat"
    assert body["k"] == 5 and body["review_stats"][0]["lecturer"] == "Lê Tân"
    reviews = [c[k]["review"] for c in body["preferences"]["constraints"] for k in ("prefer", "avoid")
               if k in c and "review" in c[k]]
    assert all(r["aspect"] == "ky_nang_giang_day" and r["sentiment"] == "positive" for r in reviews)
    assert data["parsed_prompt"] == body["preferences"] and data["prompt"] == "Em không học thứ 7"
    assert data["meta"]["algorithm"] == "cpsat" and "từ scheduler" in data["warnings"]
    assert data["pipeline"]["parser"]["model"] == "fake/model"


def test_review_stats_only_fetched_when_needed():
    clients = FakeClients()
    doc = {"version": "2.0", "constraints": [{"prefer": {"session": "sáng"}}]}
    response = client_for(FakeParser(doc), clients).post("/api/scheduling/schedule",
                                                         json={"courses": COURSES, "prompt": "học sáng"})
    assert response.status_code == 200
    assert clients.calls["sa"] == [] and clients.calls["review"] == []
    assert "review_stats" not in clients.calls["schedule"][0][0]


def test_guardrail_block_returns_422_without_parsing():
    parser = FakeParser(REVIEW_DOC)
    clients = FakeClients(guardrail={"is_valid": False, "severity": "block", "message": "Ngôn từ không phù hợp",
                                     "issues": [{"type": "block", "message": "x"}]})
    response = client_for(parser, clients).post("/api/scheduling/schedule", json={"courses": COURSES, "prompt": "..."})
    assert response.status_code == 422
    assert response.get_json()["error"] == "prompt_blocked"
    assert parser.calls == [] and clients.calls["schedule"] == []


def test_guardrail_down_fails_open_with_warning():
    clients = FakeClients(guardrail=UpstreamError("guardrails", "không kết nối được"))
    response = client_for(FakeParser(REVIEW_DOC), clients).post("/api/scheduling/schedule",
                                                                json={"courses": COURSES, "prompt": "x"})
    assert response.status_code == 200
    assert any("Guardrail" in w for w in response.get_json()["warnings"])


def test_parse_failure_returns_422():
    response = client_for(FakeParser(ok=False), FakeClients()).post("/api/scheduling/schedule",
                                                                    json={"courses": COURSES, "prompt": "abc"})
    assert response.status_code == 422 and response.get_json()["error"] == "parse_failed"


def test_sa_and_review_failures_become_warnings():
    clients = FakeClients(sa_error=True, review_error=True)
    response = client_for(FakeParser(REVIEW_DOC), clients).post("/api/scheduling/schedule",
                                                                json={"courses": COURSES, "prompt": "x"})
    assert response.status_code == 200
    warnings = response.get_json()["warnings"]
    assert any("SA" in w for w in warnings) and any("Review Service" in w for w in warnings)
    assert "review_stats" not in clients.calls["schedule"][0][0]


def test_reschedule_with_saved_preferences_skips_guardrail_and_model():
    parser, clients = FakeParser(REVIEW_DOC), FakeClients()
    saved = {"version": "2.0", "constraints": [{"prefer": {"review": {"phrase": "giảng viên vui tính",
                                                                       "aspect": "hanh_vi", "sentiment": "positive"}}}]}
    response = client_for(parser, clients).post("/api/scheduling/reschedule", json={
        "courses": COURSES, "prompt": "cũ", "preferences": saved,
        "pinned": [{"course": "Cơ sở dữ liệu", "class_index": 2}]})
    assert response.status_code == 200
    assert parser.calls == [] and clients.calls["guardrail"] == 0
    assert clients.calls["sa"] == []                                   # review đã đủ aspect/sentiment
    body, reschedule = clients.calls["schedule"][0]
    assert reschedule is True and body["pinned"] == [{"course": "Cơ sở dữ liệu", "class_index": "2"}]
    assert "review_stats" in body


def test_reschedule_with_new_prompt_runs_model():
    parser, clients = FakeParser(REVIEW_DOC), FakeClients()
    response = client_for(parser, clients).post("/api/scheduling/reschedule",
                                                json={"courses": COURSES, "prompt": "mới", "pinned": []})
    assert response.status_code == 200 and parser.calls == ["mới"]
    assert clients.calls["schedule"][0][1] is True


def test_legacy_v1_preferences_pass_through():
    clients = FakeClients()
    v1 = {"defaults": {"period": {"value": [1, 2], "like": True}}, "periods": []}
    response = client_for(FakeParser(), clients).post("/api/scheduling/reschedule",
                                                      json={"courses": COURSES, "preferences": v1, "pinned": []})
    assert response.status_code == 200
    assert clients.calls["schedule"][0][0]["preferences"] == v1


@pytest.mark.parametrize("error,status", [
    (UpstreamError("scheduler", "không kết nối được"), 502),
    (SchedulerRejected(400, {"error": "Thiếu 'courses'"}), 400),
])
def test_scheduler_errors(error, status):
    response = client_for(FakeParser(REVIEW_DOC), FakeClients(scheduler_error=error)).post(
        "/api/scheduling/schedule", json={"courses": COURSES, "prompt": "x"})
    assert response.status_code == status


@pytest.mark.parametrize("payload", [{}, {"courses": [], "prompt": "x"}, {"courses": COURSES}, {"courses": [{"x": 1}], "prompt": "x"}])
def test_bad_requests(payload):
    response = client_for(FakeParser(REVIEW_DOC), FakeClients()).post("/api/scheduling/schedule", json=payload)
    assert response.status_code == 400


def test_model_not_loaded_returns_503():
    response = client_for(None, FakeClients()).post("/api/scheduling/schedule", json={"courses": COURSES, "prompt": "x"})
    assert response.status_code == 503


def test_health_and_old_route_removed():
    client = client_for(FakeParser(), FakeClients())
    assert client.get("/health").get_json() == {"status": "ok", "model_loaded": True, "model_id": "fake/model",
                                                "model_backend": None, "model_file": None}
    assert client.post("/api/convert", json={}).status_code == 404


def test_postprocess_repair_matches_training_repo():
    doc, notes = repair('{"constraints":[{"prefer":{"review":{"phrase":"giảng viên dạy dễ hiểu","aspect":"x",'
                        '"sentiment":"positive"}},"level":"normal"}]}', "x")
    assert doc["constraints"] == [{"prefer": {"review": {"phrase": "giảng viên dạy dễ hiểu"}}}]
    assert repair('{"constraints": [', "x")[0] is None
    assert repair('{"version":"2.0","constraints":[{"prefer":{"start_time":{"min":"8"}}}]}', "x")[0][
        "constraints"][0]["prefer"]["start_time"] == {"min": "08:00"}


def test_request_id_is_forwarded_to_downstream_services(monkeypatch):
    """ServiceClients thật: X-Request-Id của request (do gateway gắn) đi kèm mọi lời gọi xuống service khác."""
    import requests

    sent = []

    class Response:
        status_code = 200

        def __init__(self, url):
            self.url = url

        def json(self):
            if self.url.endswith("/api/validate"):
                return {"is_valid": True, "severity": "ok"}
            if self.url.endswith("/predict"):
                return {"sentiment": "positive", "aspect": "ky_nang_giang_day"}
            return []

    def fake_request(method, url, timeout=None, **kwargs):
        sent.append((url, (kwargs.get("headers") or {}).get("X-Request-Id")))
        return Response(url)

    monkeypatch.setattr(requests, "request", fake_request)
    client = create_app(parser=FakeParser(REVIEW_DOC), clients=ServiceClients(Config), db=fake_db()).test_client()
    response = client.post("/api/scheduling/schedule", headers={"X-Request-Id": "abc-123"},
                           json={"courses": COURSES, "prompt": "Em không học thứ 7"})

    assert response.status_code == 200
    # solver chạy trong process: không còn lời gọi HTTP tới Scheduling Service
    assert [url.rsplit("/", 1)[-1] for url, _ in sent] == ["validate", "predict", "lecturer-stats"]
    assert {request_id for _, request_id in sent} == {"abc-123"}


def test_unsafe_request_id_is_replaced(monkeypatch):
    from app.text.request_id import current_request_id

    app = create_app(parser=FakeParser(), clients=FakeClients())
    with app.test_request_context(headers={"X-Request-Id": "bad id; x" + "y" * 80}):
        assert len(current_request_id()) == 36
    with app.test_request_context(headers={"X-Request-Id": "abc-123"}):
        assert current_request_id() == "abc-123"


def test_model_busy_returns_503_without_scheduling():
    clients = FakeClients()
    response = client_for(FakeParser(ModelBusy("bận")), clients).post(
        "/api/scheduling/schedule", json={"courses": COURSES, "prompt": "học sáng"})
    assert response.status_code == 503
    assert response.get_json()["error"] == "model_busy"
    assert clients.calls["schedule"] == []


def test_every_step_stays_within_request_budget():
    """Tổng thời gian nhỏ hơn timeout 180 s của gateway: mỗi bước chỉ dùng phần thời gian còn lại."""
    parser, clients = FakeParser(REVIEW_DOC), FakeClients()
    response = client_for(parser, clients).post("/api/scheduling/schedule",
                                                json={"courses": COURSES, "prompt": "Em không học thứ 7"})
    assert response.status_code == 200
    reserve = Config.SCHEDULER_TIME_LIMIT + 5
    assert parser.wait <= Config.MODEL_QUEUE_TIMEOUT
    for step in ("guardrail", "sa", "review"):
        assert clients.timeouts[step] <= Config.REQUEST_BUDGET - reserve
    assert Config.SCHEDULER_TIME_LIMIT + 5 <= clients.timeouts["schedule"] <= Config.REQUEST_BUDGET
    assert Config.REQUEST_BUDGET < 180


def test_out_of_time_returns_503_instead_of_gateway_timeout(monkeypatch):
    monkeypatch.setattr(Config, "REQUEST_BUDGET", 1.0)
    clients = FakeClients()
    response = client_for(FakeParser(REVIEW_DOC), clients).post(
        "/api/scheduling/schedule", json={"courses": COURSES, "prompt": "học sáng"})
    assert response.status_code == 503
    assert response.get_json()["error"] == "deadline_exceeded"
    assert clients.calls["schedule"] == []


# ------------------------------------------------------------ solver trong cùng process (ServiceClients thật)

class StubHttpClients(ServiceClients):
    """Guardrail / SA / Review giả, còn schedule() là hàm thật (gọi app.api.v2.schedule_api._solve)."""

    def __init__(self):
        super().__init__(Config)

    def validate_prompt(self, prompt, timeout=None):
        return {"is_valid": True, "severity": "ok"}

    def predict_sentiment(self, text, timeout=None):
        return {"sentiment": "positive", "aspect": "ky_nang_giang_day"}

    def review_stats(self, subjects, timeout=None):
        return [{"subject": "Cơ sở dữ liệu", "lecturer": "Lê Tân", "aspect": "ky_nang_giang_day",
                 "positive": 3, "negative": 0, "total": 3}]


def test_schedule_runs_real_solver_in_process():
    client = client_for(FakeParser(REVIEW_DOC), StubHttpClients(), db=fake_db())
    response = client.post("/api/scheduling/schedule", json={"courses": COURSES, "prompt": "Em không học thứ 7"})
    assert response.status_code == 200
    data = response.get_json()
    assert data["meta"]["algorithm"] == "cpsat" and data["meta"]["optimal"] is True
    assert 1 <= len(data["schedules"]) <= Config.SCHEDULE_K
    best = data["schedules"][0]
    by_course = {c["course_name"]: c for c in best["classes"]}
    assert set(by_course) == {"Cơ sở dữ liệu", "Kiến trúc máy tính"}
    assert by_course["Cơ sở dữ liệu"]["day"] != "Thứ Bảy"
    for schedule in data["schedules"]:
        slots = [(c["day"], p) for c in schedule["classes"] for p in c["periods"]]
        assert len(slots) == len(set(slots))
    assert data["parsed_prompt"]["constraints"][1]["prefer"]["review"]["aspect"] == "ky_nang_giang_day"
    assert data["pipeline"]["review_stats"] == {"rows": 1}


def test_reschedule_real_solver_keeps_pinned_class():
    client = client_for(FakeParser(), StubHttpClients(), db=fake_db())
    response = client.post("/api/scheduling/reschedule", json={
        "courses": COURSES, "preferences": {"version": "2.0", "constraints": [{"avoid": {"day": "thứ 2"}}]},
        "pinned": [{"course": "Cơ sở dữ liệu", "class_index": "1"}]})
    assert response.status_code == 200
    for schedule in response.get_json()["schedules"]:
        db_class = next(c for c in schedule["classes"] if c["course_name"] == "Cơ sở dữ liệu")
        assert db_class["class_index"] == "1"


def test_solver_rejection_is_returned_as_is():
    """_solve trả 4xx (pinned môn không có) -> SchedulerRejected -> trả nguyên status/body."""
    client = client_for(FakeParser(), StubHttpClients(), db=fake_db())
    response = client.post("/api/scheduling/reschedule", json={
        "courses": COURSES, "preferences": {"version": "2.0", "constraints": []},
        "pinned": [{"course": "Môn lạ", "class_index": "1"}]})
    assert response.status_code == 400
    assert "error" in response.get_json()


def test_solver_crash_returns_502():
    client = client_for(FakeParser(REVIEW_DOC), StubHttpClients(), db={CLASSES_COLLECTION: BrokenCollection()})
    response = client.post("/api/scheduling/schedule", json={"courses": COURSES, "prompt": "x"})
    assert response.status_code == 502
    assert response.get_json()["error"] == "Lỗi khi gọi scheduler"


def test_scheduler_client_raises_typed_errors():
    app = create_app(parser=FakeParser(), clients=FakeClients(), db=fake_db())
    with app.test_request_context():
        with pytest.raises(SchedulerRejected) as rejected:
            ServiceClients(Config).schedule({"courses": COURSES})     # thiếu preferences
        assert rejected.value.status == 400


# ------------------------------------------------------------------------------- app gộp

def test_one_app_serves_text_and_scheduler_routes_without_cors():
    client = client_for(FakeParser(), FakeClients(), db=fake_db())
    response = client.post("/api/v2/schedule", json={"courses": COURSES, "preferences": {"constraints": []}},
                           headers={"Origin": "http://localhost:3001"})
    assert response.status_code == 200 and response.get_json()["schedules"]
    assert "Access-Control-Allow-Origin" not in response.headers          # gateway lo CORS
    paths = client.get("/apispec.json").get_json()["paths"]
    for path in ("/api/scheduling/schedule", "/api/scheduling/reschedule", "/api/scheduling/parse", "/health",
                 "/api/v2/schedule", "/api/preferences/validate", "/internal/classes/import"):
        assert path in paths


def test_vendored_schema_matches_spec():
    """app/text/llm/schema.json (kiểm output của model) phải trùng từng byte với docs/specs/json_v2/schema.json."""
    assert SCHEMA_PATH == ROOT / "app" / "text" / "llm" / "schema.json"
    assert filecmp.cmp(SCHEMA_PATH, ROOT / "docs" / "specs" / "json_v2" / "schema.json", shallow=False)


# ------------------------------------------------------------ tuỳ chọn use_reviews / weights

def test_use_reviews_false_skips_sa_and_review_service():
    parser, clients = FakeParser(REVIEW_DOC), FakeClients()
    response = client_for(parser, clients).post("/api/scheduling/schedule", json={
        "courses": COURSES, "prompt": "Em thích giảng viên dạy dễ hiểu", "use_reviews": False})
    assert response.status_code == 200
    assert clients.calls["sa"] == [] and clients.calls["review"] == []
    body, _ = clients.calls["schedule"][0]
    assert body["reviews_disabled"] is True and "review_stats" not in body
    pipeline = response.get_json()["pipeline"]
    assert pipeline["review"] == {"enabled": False, "skipped": 2}
    assert "sa" not in pipeline and "review_stats" not in pipeline


def test_use_reviews_true_is_the_default_behaviour():
    clients = FakeClients()
    client_for(FakeParser(REVIEW_DOC), clients).post("/api/scheduling/schedule", json={
        "courses": COURSES, "prompt": "x", "use_reviews": True})
    assert clients.calls["sa"] == ["giảng viên dạy dễ hiểu"] and len(clients.calls["review"]) == 1
    body, _ = clients.calls["schedule"][0]
    assert "reviews_disabled" not in body


def test_use_reviews_false_progress_has_no_review_steps():
    app = create_app(parser=FakeParser(REVIEW_DOC), clients=FakeClients(), db=fake_db())
    steps = []
    with app.app_context():
        app.pipeline.run(COURSES, "x", progress=steps.append, use_reviews=False)
    assert steps == ["guardrail", "parse", "scheduler"]


@pytest.mark.parametrize("extra, message", [
    ({"use_reviews": "no"}, "use_reviews"),
    ({"weights": [1]}, "weights"),
    ({"weights": {"teacher": 11}}, "weights.teacher"),
    ({"weights": {"teacher": 0}}, "weights.teacher"),
    ({"weights": {"teacher": 2.5}}, "weights.teacher"),
    ({"weights": {"course": 3}}, "khoá lạ"),
])
def test_bad_options_are_rejected(extra, message):
    clients = FakeClients()
    response = client_for(FakeParser(REVIEW_DOC), clients).post(
        "/api/scheduling/schedule", json={"courses": COURSES, "prompt": "x", **extra})
    assert response.status_code == 400 and message in response.get_json()["error"]
    assert clients.calls["schedule"] == []


def test_weights_are_forwarded_to_the_solver():
    clients = FakeClients()
    client_for(FakeParser(REVIEW_DOC), clients).post("/api/scheduling/schedule", json={
        "courses": COURSES, "prompt": "x", "weights": {"teacher": 8, "day": 1}})
    body, _ = clients.calls["schedule"][0]
    assert body["weights"] == {"teacher": 8, "day": 1}


def test_real_solver_reviews_disabled_and_weights():
    client = client_for(FakeParser(REVIEW_DOC), StubHttpClients(), db=fake_db())
    data = client.post("/api/scheduling/schedule", json={
        "courses": COURSES, "prompt": "x", "use_reviews": False, "weights": {"day": 7}}).get_json()
    reasons = {item["index"]: item["reason"] for item in data["unsupported"]}
    assert reasons == {1: "Không áp dụng: bạn đã tắt lọc theo đánh giá (Review Service)",
                       2: "Không áp dụng: bạn đã tắt lọc theo đánh giá (Review Service)"}
    assert [(c["id"], c["weight"]) for c in data["constraints"]] == [(0, 7)]
    assert data["meta"]["weights"] == {"day": 7}
    assert data["pipeline"]["review"]["enabled"] is False


# Output thật của model cho câu trong job 36dc1870 (2026-12-12): `gap_days` không có trong schema.
GAP_DAYS_RAW = ('{"version":"2.0","constraints":[{"limit":"study_days","max":1},{"prefer":{"session":"sáng"}},'
                '{"prefer":{"teacher":"Trọng"}},{"limit":"gap_days","min":1},{"avoid":{"day":"thứ 7"}},'
                '{"limit":"subjects_per_day","max":3}]}')


def test_salvage_keeps_valid_constraints_and_appends_invalid_ones():
    doc, dropped = salvage(GAP_DAYS_RAW, "nên có nghỉ 1 ngày giữa tuần")
    assert dropped == 1
    assert [c.get("limit") for c in doc["constraints"]] == [
        "study_days", None, None, None, "subjects_per_day", "gap_days"]


@pytest.mark.parametrize("raw", [
    "",
    "không phải JSON",
    '{"constraints": [',
    '{"version":"2.0","constraints":[{"limit":"gap_days","min":1}]}',  # không còn ràng buộc hợp lệ
    '{"version":"2.0","constraints":[{"prefer":{"day":"thứ 2"}}]}',  # không có gì để cứu
])
def test_salvage_gives_up(raw):
    assert salvage(raw, "x") == (None, 0)


def test_salvage_repairs_valid_constraints_like_postprocess():
    raw = '{"constraints":[{"prefer":{"start_time":{"min":"8h"}},"level":"normal"},{"limit":"gap_days","min":1}]}'
    doc, dropped = salvage(raw, "x")
    assert dropped == 1 and doc["constraints"][0] == {"prefer": {"start_time": {"min": "08:00"}}}


def test_partly_invalid_model_output_still_schedules_with_warning():
    parser, clients = FakeParser(ok=False, raw=GAP_DAYS_RAW), FakeClients()
    response = client_for(parser, clients).post("/api/scheduling/schedule",
                                                json={"courses": COURSES, "prompt": "Tôi thích học buổi sáng"})
    assert response.status_code == 200
    data = response.get_json()
    sent = clients.calls["schedule"][0][0]["preferences"]
    assert len(sent["constraints"]) == 6 and sent["constraints"][-1] == {"limit": "gap_days", "min": 1}
    assert data["pipeline"]["parser"]["steps"] == ["greedy", "schema_invalid", "salvaged"]
    assert data["pipeline"]["parser"]["salvaged"] == 1
    assert any("Chưa hỗ trợ" in w for w in data["warnings"])


def test_real_solver_reports_salvaged_constraint_as_unsupported():
    client = client_for(FakeParser(ok=False, raw=GAP_DAYS_RAW), StubHttpClients(), db=fake_db())
    response = client.post("/api/scheduling/schedule", json={"courses": COURSES, "prompt": "Tôi thích học buổi sáng"})
    assert response.status_code == 200
    data = response.get_json()
    assert data["schedules"]
    # "Trọng" không dạy lớp nào trong dữ liệu test nên cũng vào unsupported (normalize như mọi khi)
    assert [u["source"] for u in data["unsupported"]] == [{"prefer": {"teacher": "Trọng"}}, {"limit": "gap_days", "min": 1}]
    assert len(data["constraints"]) == 4
