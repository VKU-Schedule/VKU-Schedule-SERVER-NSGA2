"""Chạy job xếp lịch ở nền: mặc định 1 worker (JOB_WORKERS) nên job chạy lần lượt theo thứ tự gửi,
không phải tranh khoá model, và `position` trong hàng chờ có nghĩa."""
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from app.jobs.store import QUEUED
from app.text.clients import SchedulerRejected, UpstreamError
from app.text.pipeline import PipelineError
from app.text.request_id import reset_request_id, use_request_id

log = logging.getLogger(__name__)

INTERNAL_ERROR = {"error": "internal_error", "message": "Lỗi hệ thống khi xếp lịch, vui lòng thử lại"}


class JobRunner:
    def __init__(self, app, store, executor=None, workers=1):
        self.app = app
        self.store = store
        self.executor = executor or ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="schedule-job")

    def submit(self, job_id):
        self.executor.submit(self._run, job_id)

    def _run(self, job_id):
        try:
            self._execute(job_id)
        except Exception:  # noqa: BLE001 — lỗi ngoài pipeline (vd. Mongo): ghi log, cố đánh dấu job lỗi
            log.exception("job %s failed outside the pipeline", job_id)
            try:
                self.store.finish_error(job_id, 500, INTERNAL_ERROR)
            except Exception:  # noqa: BLE001
                log.exception("could not mark job %s as failed", job_id)

    def _execute(self, job_id):
        job = self.store.get(job_id)
        if job is None or job.get("status") != QUEUED:
            return
        # Log và header gửi sang Guardrail / SA / Review mang X-Request-Id của request đã tạo job
        token = use_request_id(job.get("request_id"))
        try:
            with self.app.app_context():
                if not self.store.mark_running(job_id):
                    return
                log.info("job %s started (%s, %d courses)", job_id, job.get("type"), len(job.get("courses") or []))
                started = time.monotonic()
                try:
                    result = self.app.pipeline.run(
                        job.get("courses"), job.get("prompt"),
                        pinned=(job.get("pinned") or []) if job.get("type") == "reschedule" else None,
                        preferences=job.get("preferences"),
                        use_reviews=job.get("use_reviews", True) is not False,
                        weights=job.get("weights"),
                        progress=lambda step: self.store.set_step(job_id, step),
                    )
                except PipelineError as exc:
                    status, body = exc.status, exc.body
                except SchedulerRejected as exc:
                    log.warning("scheduler rejected job %s: %s %s", job_id, exc.status, exc.body)
                    status, body = exc.status, exc.body
                except UpstreamError as exc:
                    log.warning("upstream error in job %s: %s", job_id, exc)
                    status, body = 502, {"error": f"Lỗi khi gọi {exc.service}", "details": exc.message}
                except Exception:  # noqa: BLE001
                    log.exception("job %s crashed", job_id)
                    status, body = 500, INTERNAL_ERROR
                else:
                    self.store.finish_ok(job_id, result, _elapsed(started))
                    log.info("job %s succeeded", job_id)
                    return
                self.store.finish_error(job_id, status, body, _elapsed(started))
                log.info("job %s failed: %s %s", job_id, status, body.get("error") if isinstance(body, dict) else body)
        finally:
            reset_request_id(token)


def _elapsed(started):
    return round((time.monotonic() - started) * 1000, 1)
