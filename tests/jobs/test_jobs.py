"""Job xếp lịch chạy nền + lịch sử (app/jobs): Mongo giả bằng mongomock, model / service giả như tests/text."""
import logging
import threading

import mongomock
import pytest

from app.jobs.runner import JobRunner
from app.jobs.store import FAILED, QUEUED, RUNNING, SUCCEEDED, JobStore, bson_safe, error_info
from app.main import create_app
from app.text.clients import SchedulerRejected, UpstreamError
from app.text.llm.parser import ModelBusy
from app.text.request_id import current_request_id
from tests.text.test_pipeline import COURSES, REVIEW_DOC, FakeClients, FakeParser, fake_db

STUDENT = {"X-User-Id": "7", "X-User-Email": "sv7@vku.udn.vn", "X-User-Role": "STUDENT"}
OTHER = {"X-User-Id": "8", "X-User-Email": "sv8@vku.udn.vn", "X-User-Role": "STUDENT"}
ADMIN = {"X-User-Id": "1", "X-User-Role": "ADMIN"}
BODY = {"type": "schedule", "courses": COURSES, "prompt": "Em không học thứ 7"}


class InlineExecutor:
    """Chạy job ngay khi submit (test không phải chờ thread)."""

    def submit(self, fn, *args):
        fn(*args)


class ManualExecutor:
    """Giữ job lại; run_all() mới chạy: để thấy trạng thái queued / position."""

    def __init__(self):
        self.tasks = []

    def submit(self, fn, *args):
        self.tasks.append((fn, args))

    def run_all(self):
        tasks, self.tasks = self.tasks, []
        for fn, args in tasks:
            fn(*args)


@pytest.fixture
def store():
    return JobStore(mongomock.MongoClient().db.scheduling_jobs)


def make(store, parser=None, clients=None, executor=None):
    app = create_app(parser=parser or FakeParser(REVIEW_DOC), clients=clients or FakeClients(), db=fake_db(),
                     job_store=store, job_executor=executor or InlineExecutor())
    return app, app.test_client()


def submit(client, body=BODY, headers=STUDENT):
    return client.post("/api/scheduling/jobs", json=body, headers=headers)


# ------------------------------------------------------------------ gửi job
def test_submit_runs_job_and_stores_full_result(store):
    parser, clients = FakeParser(REVIEW_DOC), FakeClients()
    _, client = make(store, parser, clients)
    response = submit(client, headers={**STUDENT, "X-Request-Id": "req-123"})
    assert response.status_code == 202
    created = response.get_json()
    assert created["status"] == QUEUED and created["type"] == "schedule" and created["position"] == 0
    assert created["created_at"].endswith("Z")

    job = client.get(f"/api/scheduling/jobs/{created['id']}", headers=STUDENT).get_json()
    assert job["status"] == SUCCEEDED and job["step"] is None and job["error"] is None
    assert job["courses"] == [{"name": "Cơ sở dữ liệu"}, {"name": "Kiến trúc máy tính"}]
    assert job["prompt"] == "Em không học thứ 7" and job["pinned"] is None and job["preferences_given"] is False
    # result = đúng response của route đồng bộ
    assert job["result"]["prompt"] == "Em không học thứ 7"
    assert job["result"]["parsed_prompt"]["constraints"][0] == {"avoid": {"day": "thứ 7"}}
    assert job["result"]["pipeline"]["parser"]["model"] == "fake/model"
    assert job["schedule_count"] == 0 and job["elapsed_ms"] is not None
    assert job["started_at"] and job["finished_at"]
    assert clients.calls["guardrail"] == 1 and parser.calls == ["Em không học thứ 7"]
    stored = store.get(created["id"])
    assert stored["user_id"] == "7" and stored["user_email"] == "sv7@vku.udn.vn" and stored["request_id"] == "req-123"


def test_reschedule_job_passes_pinned_and_saved_preferences(store):
    parser, clients = FakeParser(REVIEW_DOC), FakeClients()
    _, client = make(store, parser, clients)
    body = {"type": "reschedule", "courses": COURSES, "prompt": "cũ",
            "pinned": [{"course": "Cơ sở dữ liệu", "class_index": 1}], "preferences": REVIEW_DOC}
    job_id = submit(client, body).get_json()["id"]
    job = client.get(f"/api/scheduling/jobs/{job_id}", headers=STUDENT).get_json()
    assert job["status"] == SUCCEEDED and job["preferences_given"] is True
    assert job["pinned"] == [{"course": "Cơ sở dữ liệu", "class_index": "1"}]
    sent, reschedule = clients.calls["schedule"][0]
    assert reschedule is True and sent["pinned"] == job["pinned"]
    assert parser.calls == [] and clients.calls["guardrail"] == 0      # preferences đã lưu: bỏ qua model


def test_preferences_as_json_string_and_ignored_for_schedule(store):
    parser = FakeParser(REVIEW_DOC)
    _, client = make(store, parser)
    body = {"type": "reschedule", "courses": COURSES, "pinned": [], "preferences": '{"version": "2.0", "constraints": []}'}
    assert submit(client, body).status_code == 202
    assert parser.calls == []
    # type schedule: preferences không dùng, vẫn cần prompt
    response = submit(client, {"courses": COURSES, "preferences": REVIEW_DOC})
    assert response.status_code == 400 and response.get_json()["error"] == "Thiếu 'prompt'"


@pytest.mark.parametrize("body, message", [
    ([1, 2], "Body phải là JSON object"),
    ({"prompt": "x"}, "Thiếu 'courses' (mảng các môn {name, sub_topic})"),
    ({"courses": COURSES}, "Thiếu 'prompt'"),
    ({"courses": COURSES, "prompt": "x", "type": "other"}, "'type' phải là 'schedule' hoặc 'reschedule'"),
    ({"type": "reschedule", "courses": COURSES, "pinned": "x", "prompt": "x"}, "'pinned' phải là mảng"),
    ({"type": "reschedule", "courses": COURSES, "pinned": [], "preferences": "{bad"}, "'preferences' không phải JSON hợp lệ"),
    ({**BODY, "use_reviews": "yes"}, "'use_reviews' phải là true/false"),
    ({**BODY, "weights": {"teacher": 11}}, "'weights.teacher' phải là số nguyên từ 1 đến 10"),
    ({**BODY, "weights": "teacher=5"}, "'weights' phải là object {khoá: số nguyên}"),
])
def test_bad_body_is_rejected_before_queueing(store, body, message):
    _, client = make(store)
    response = submit(client, body)
    assert response.status_code == 400 and response.get_json()["error"] == message
    assert store.collection.count_documents({}) == 0


def test_missing_user_id_is_401(store):
    _, client = make(store)
    assert submit(client, headers={}).status_code == 401
    assert client.get("/api/scheduling/jobs").status_code == 401


def test_without_job_store_routes_return_503():
    app = create_app(parser=FakeParser(REVIEW_DOC), clients=FakeClients(), db=fake_db())
    response = app.test_client().post("/api/scheduling/jobs", json=BODY, headers=STUDENT)
    assert response.status_code == 503 and response.get_json()["error"] == "jobs_unavailable"


# ------------------------------------------------------------------ lỗi trong job
@pytest.mark.parametrize("parser, clients, status, code", [
    (FakeParser(REVIEW_DOC), FakeClients(guardrail={"is_valid": False, "message": "Lạc đề"}), 422, "prompt_blocked"),
    (FakeParser(REVIEW_DOC, ok=False), FakeClients(), 422, "parse_failed"),
    (FakeParser(ModelBusy()), FakeClients(), 503, "model_busy"),
    (FakeParser(REVIEW_DOC), FakeClients(scheduler_error=UpstreamError("scheduler", "lỗi khi xếp lịch")), 502, "upstream_error"),
    (FakeParser(REVIEW_DOC), FakeClients(scheduler_error=SchedulerRejected(400, {"error": "Thiếu 'courses'"})), 400, "bad_request"),
    (FakeParser(REVIEW_DOC), FakeClients(scheduler_error=RuntimeError("boom")), 500, "internal_error"),
])
def test_failed_job_keeps_error_body(store, parser, clients, status, code):
    _, client = make(store, parser, clients)
    job_id = submit(client).get_json()["id"]
    job = client.get(f"/api/scheduling/jobs/{job_id}", headers=STUDENT).get_json()
    assert job["status"] == FAILED and job["result"] is None
    assert job["error"]["status"] == status and job["error"]["code"] == code
    assert job["error"]["message"] and isinstance(job["error"]["body"], dict)


def test_blocked_prompt_error_body_is_the_sync_body(store):
    clients = FakeClients(guardrail={"is_valid": False, "message": "Lạc đề", "suggestion": "Viết lại", "issues": ["x"]})
    _, client = make(store, clients=clients)
    job_id = submit(client).get_json()["id"]
    error = client.get(f"/api/scheduling/jobs/{job_id}", headers=STUDENT).get_json()["error"]
    assert error["body"] == {"error": "prompt_blocked", "message": "Lạc đề", "suggestion": "Viết lại", "issues": ["x"]}
    assert error["message"] == "Lạc đề"


def test_failure_outside_pipeline_marks_job_failed(store, monkeypatch):
    _, client = make(store)
    monkeypatch.setattr(store, "mark_running", lambda job_id: (_ for _ in ()).throw(ConnectionError("mongo down")))
    job_id = submit(client).get_json()["id"]
    assert store.get(job_id)["status"] == FAILED and store.get(job_id)["error"]["code"] == "internal_error"


# ------------------------------------------------------------------ tiến trình, hàng chờ
def test_progress_steps_and_request_id_in_worker(store):
    seen = []

    class RecordingClients(FakeClients):
        def validate_prompt(self, prompt, timeout=None):
            seen.append(("guardrail", current_request_id()))
            return super().validate_prompt(prompt, timeout)

    app, client = make(store, clients=RecordingClients(), executor=ManualExecutor())
    steps = []
    original = store.set_step
    store.set_step = lambda job_id, step: (steps.append(step), original(job_id, step))
    job_id = submit(client, headers={**STUDENT, "X-Request-Id": "req-abc"}).get_json()["id"]
    # worker chạy ngoài request context (như ThreadPoolExecutor thật)
    app.job_runner.executor.run_all()
    assert steps == ["guardrail", "parse", "sa", "review_stats", "scheduler"]
    assert seen == [("guardrail", "req-abc")]
    assert current_request_id() is None
    assert store.get(job_id)["status"] == SUCCEEDED


def test_queue_position_and_running_step(store):
    app, client = make(store, executor=ManualExecutor())
    first = submit(client).get_json()
    second = submit(client, headers=OTHER).get_json()
    assert (first["position"], second["position"]) == (0, 1)
    assert client.get(f"/api/scheduling/jobs/{second['id']}", headers=OTHER).get_json()["position"] == 1
    store.mark_running(first["id"])
    store.set_step(first["id"], "parse")
    running = client.get(f"/api/scheduling/jobs/{first['id']}", headers=STUDENT).get_json()
    assert running["status"] == RUNNING and running["step"] == "parse" and running["position"] is None
    assert client.get(f"/api/scheduling/jobs/{second['id']}", headers=OTHER).get_json()["position"] == 1
    # job đã chạy rồi (không còn queued) thì worker bỏ qua
    app.job_runner.executor.run_all()
    assert store.get(first["id"])["status"] == RUNNING
    assert store.get(second["id"])["status"] == SUCCEEDED


def test_real_thread_pool_runs_job(store):
    done = threading.Event()

    class SignallingClients(FakeClients):
        def schedule(self, body, reschedule=False, timeout=None):
            try:
                return super().schedule(body, reschedule, timeout)
            finally:
                done.set()

    app = create_app(parser=FakeParser(REVIEW_DOC), clients=SignallingClients(), db=fake_db(), job_store=store)
    job_id = app.test_client().post("/api/scheduling/jobs", json=BODY, headers=STUDENT).get_json()["id"]
    assert done.wait(5)
    app.job_runner.executor.shutdown(wait=True)
    assert store.get(job_id)["status"] == SUCCEEDED


def test_recover_fails_running_and_returns_queued_in_order(store):
    app, client = make(store, executor=ManualExecutor())
    running = submit(client).get_json()["id"]
    queued_a = submit(client).get_json()["id"]
    queued_b = submit(client).get_json()["id"]
    store.mark_running(running)
    assert [job["_id"] for job in store.recover()] == [queued_a, queued_b]
    job = client.get(f"/api/scheduling/jobs/{running}", headers=STUDENT).get_json()
    assert job["status"] == FAILED and job["error"]["code"] == "interrupted" and job["error"]["status"] == 503


# ------------------------------------------------------------------ lịch sử
def test_student_sees_only_own_jobs_newest_first_with_paging(store):
    _, client = make(store)
    mine = [submit(client, {**BODY, "prompt": f"yêu cầu {i}"}).get_json()["id"] for i in range(3)]
    other = submit(client, headers=OTHER).get_json()["id"]

    page = client.get("/api/scheduling/jobs?size=2", headers=STUDENT).get_json()
    assert page["total"] == 3 and page["page"] == 0 and page["size"] == 2
    assert [item["id"] for item in page["items"]] == [mine[2], mine[1]]
    assert "result" not in page["items"][0] and "user_email" not in page["items"][0]
    assert page["items"][0]["prompt"] == "yêu cầu 2" and page["items"][0]["schedule_count"] == 0
    page2 = client.get("/api/scheduling/jobs?size=2&page=1", headers=STUDENT).get_json()
    assert [item["id"] for item in page2["items"]] == [mine[0]]
    # job của người khác -> 404
    assert client.get(f"/api/scheduling/jobs/{other}", headers=STUDENT).status_code == 404
    assert client.get("/api/scheduling/jobs/khong-co", headers=STUDENT).status_code == 404
    assert client.get("/api/scheduling/jobs?size=abc", headers=STUDENT).status_code == 400


def test_admin_lists_all_jobs_with_filters(store):
    _, client = make(store)
    ok_id = submit(client).get_json()["id"]
    blocked = make(store, clients=FakeClients(guardrail={"is_valid": False}))[1]
    failed_id = submit(blocked, headers=OTHER).get_json()["id"]

    data = client.get("/api/admin/scheduling/jobs", headers=ADMIN).get_json()
    assert data["total"] == 2 and {item["user_email"] for item in data["items"]} == {"sv7@vku.udn.vn", "sv8@vku.udn.vn"}
    by_status = client.get("/api/admin/scheduling/jobs?status=failed", headers=ADMIN).get_json()
    assert [item["id"] for item in by_status["items"]] == [failed_id]
    by_user = client.get("/api/admin/scheduling/jobs?user=SV7@", headers=ADMIN).get_json()
    assert [item["id"] for item in by_user["items"]] == [ok_id]
    assert client.get("/api/admin/scheduling/jobs?user=8", headers=ADMIN).get_json()["items"][0]["id"] == failed_id
    assert client.get("/api/admin/scheduling/jobs?type=reschedule", headers=ADMIN).get_json()["total"] == 0
    assert client.get("/api/admin/scheduling/jobs?status=done", headers=ADMIN).status_code == 400
    assert client.get("/api/admin/scheduling/jobs?user=.*", headers=ADMIN).get_json()["total"] == 0   # regex bị escape

    detail = client.get(f"/api/admin/scheduling/jobs/{ok_id}", headers=ADMIN).get_json()
    assert detail["user_id"] == "7" and detail["result"]["prompt"] == "Em không học thứ 7"
    assert client.get("/api/admin/scheduling/jobs/khong-co", headers=ADMIN).status_code == 404


def test_admin_routes_require_admin_role(store):
    _, client = make(store)
    assert client.get("/api/admin/scheduling/jobs", headers=STUDENT).status_code == 403
    assert client.get("/api/admin/scheduling/jobs").status_code == 401
    job_id = submit(client).get_json()["id"]
    assert client.get(f"/api/admin/scheduling/jobs/{job_id}", headers=STUDENT).status_code == 403


# ------------------------------------------------------------------ store
def test_bson_safe_and_error_info():
    assert bson_safe({"a": [2 ** 70, 5, True], "b": "x"}) == {"a": [float(2 ** 70), 5, True], "b": "x"}
    assert error_info(503, {"error": "model_busy", "message": "bận"})["code"] == "model_busy"
    assert error_info(400, {"error": "Thiếu 'prompt'"})["code"] == "bad_request"
    assert error_info(400, {"error": "Thiếu 'prompt'"})["message"] == "Thiếu 'prompt'"
    assert error_info(502, {"error": "Lỗi khi gọi sa", "details": "HTTP 500"})["code"] == "upstream_error"


def test_finish_ok_stores_huge_search_space(store):
    job = store.create(user_id="7", user_email=None, job_type="schedule", courses=COURSES, prompt="x",
                       pinned=None, preferences=None, request_id=None)
    store.mark_running(job["_id"])
    store.finish_ok(job["_id"], {"schedules": [{}, {}], "meta": {"search_space": 31 ** 20}}, 12.5)
    saved = store.get(job["_id"])
    assert saved["status"] == SUCCEEDED and saved["schedule_count"] == 2
    assert saved["result"]["meta"]["search_space"] == float(31 ** 20)


def test_ensure_indexes(store):
    store.ensure_indexes()
    assert len(store.collection.index_information()) == 4      # _id + 3 index


def test_runner_logs_job_lifecycle(store, caplog):
    app, client = make(store)
    with caplog.at_level(logging.INFO, logger="app"):
        job_id = submit(client).get_json()["id"]
    messages = [record.getMessage() for record in caplog.records]
    assert any(f"job {job_id} queued" in m for m in messages)
    assert any(f"job {job_id} succeeded" in m for m in messages)
    assert isinstance(app.job_runner, JobRunner)


# ------------------------------------------------------------------ tuỳ chọn use_reviews / weights
def test_job_options_are_stored_passed_and_returned(store):
    clients = FakeClients()
    app, client = make(store, clients=clients, executor=ManualExecutor())
    steps = []
    original = store.set_step
    store.set_step = lambda job_id, step: (steps.append(step), original(job_id, step))
    job_id = submit(client, {**BODY, "use_reviews": False, "weights": {"teacher": 8}}).get_json()["id"]
    app.job_runner.executor.run_all()
    assert steps == ["guardrail", "parse", "scheduler"]
    assert clients.calls["sa"] == [] and clients.calls["review"] == []
    body, _ = clients.calls["schedule"][0]
    assert body["weights"] == {"teacher": 8} and body["reviews_disabled"] is True
    job = client.get(f"/api/scheduling/jobs/{job_id}", headers=STUDENT).get_json()
    assert job["use_reviews"] is False and job["weights"] == {"teacher": 8}
    assert job["result"]["pipeline"]["review"]["enabled"] is False
    summary = client.get("/api/admin/scheduling/jobs", headers=ADMIN).get_json()["items"][0]
    assert summary["use_reviews"] is False and summary["weights"] == {"teacher": 8}


def test_job_options_default_and_old_jobs(store):
    _, client = make(store)
    job_id = submit(client).get_json()["id"]
    job = client.get(f"/api/scheduling/jobs/{job_id}", headers=STUDENT).get_json()
    assert job["use_reviews"] is True and job["weights"] is None
    # job tạo trước khi có 2 field này
    store.collection.update_one({"_id": job_id}, {"$unset": {"use_reviews": "", "weights": ""}})
    job = client.get(f"/api/scheduling/jobs/{job_id}", headers=STUDENT).get_json()
    assert job["use_reviews"] is True and job["weights"] is None
