"""Scheduling Service: prompt tiếng Việt -> JSON v2 (Qwen3-0.6B) -> Guardrail, SA, Review -> solver v2, cùng các
API xếp lịch v1/v2, tìm môn và import lớp. Không bật CORS: FE gọi qua API Gateway, gateway lo CORS."""
import logging
import os
import sys

from flask import Flask
from flasgger import Swagger

from app.api.internal_api import internal_bp
from app.api.list_all_api import list_all_bp
from app.api.preferences_api import preferences_bp
from app.api.schedule_api import schedule_bp
from app.api.search_api import search_bp
from app.api.v2.schedule_api import schedule_v2_bp
from app.jobs.routes import jobs_bp
from app.jobs.runner import JobRunner
from app.jobs.store import JobStore
from app.text.clients import ServiceClients
from app.text.pipeline import SchedulingPipeline
from app.text.request_id import configure_logging
from app.text.routes import main_bp
from app.text.settings import Config

_SWAGGER_CONFIG = {
    "headers": [],
    "specs": [
        {
            "endpoint": "apispec",
            "route": "/apispec.json",
            "rule_filter": lambda rule: True,
            "model_filter": lambda tag: True,
        }
    ],
    "static_url_path": "/flasgger_static",
    "swagger_ui": True,
    "specs_route": "/api-docs",
}

_SWAGGER_TEMPLATE = {
    "swagger": "2.0",
    "info": {
        "title": "Scheduling Service",
        "description": "Prompt tiếng Việt -> JSON v2 (Qwen3-0.6B) -> Guardrail, SA, Review -> solver v2 (CP-SAT); "
                       "API xếp lịch v1/v2, tìm môn, import lớp",
        "version": "3.1.0",
    },
    # Đường dẫn trong spec đã gồm /api, /internal, /health
    "basePath": "/",
    "schemes": ["http", "https"],
}


def create_app(parser=None, clients=None, db=None, config=Config, job_store=None, job_executor=None):
    """parser: ScheduleParser đã nạp (None khi test hoặc chưa nạp model). db: database Mongo (`university_db`).
    job_store: JobStore (lịch sử + hàng chờ job); None thì các route /api/scheduling/jobs trả 503.
    job_executor: nơi chạy job (mặc định ThreadPoolExecutor(JOB_WORKERS); test truyền executor chạy ngay)."""
    # Tên "app" (không phải __name__ = "__main__" khi chạy `python -m app.main`): app.logger là logger của
    # package `app`, nên log của app.text.pipeline, app.api... cũng có request id
    app = Flask("app")
    app.json.ensure_ascii = False
    configure_logging(app.logger)
    Swagger(app, config=_SWAGGER_CONFIG, template=_SWAGGER_TEMPLATE)

    app.db = db
    app.pipeline = SchedulingPipeline(parser, clients or ServiceClients(config), config)
    app.job_store = job_store
    app.job_runner = JobRunner(app, job_store, executor=job_executor, workers=config.JOB_WORKERS) \
        if job_store is not None else None

    app.register_blueprint(schedule_bp, url_prefix="/api")
    app.register_blueprint(search_bp, url_prefix="/api")
    app.register_blueprint(list_all_bp, url_prefix="/api")
    app.register_blueprint(preferences_bp, url_prefix="/api")
    app.register_blueprint(schedule_v2_bp, url_prefix="/api/v2")
    # Nội bộ: API Gateway không route /internal/**
    app.register_blueprint(internal_bp, url_prefix="/internal")
    # /api/scheduling/schedule|reschedule|parse (đồng bộ, gateway không mở ra ngoài) và /health
    app.register_blueprint(main_bp)
    # /api/scheduling/jobs (sinh viên) và /api/admin/scheduling/jobs (admin): job chạy nền + lịch sử
    app.register_blueprint(jobs_bp)
    return app


def main():
    from dotenv import load_dotenv

    from app.config.database_configuration import get_database
    from app.text.llm.parser import ScheduleParser

    load_dotenv()
    log = logging.getLogger("app")
    configure_logging(log)
    db = get_database()

    log.info("Loading model %s...", Config.MODEL_ID)
    try:
        parser = ScheduleParser(Config.MODEL_ID, token=Config.HF_TOKEN, device=Config.DEVICE,
                                max_new_tokens=Config.MAX_NEW_TOKENS, backend=Config.MODEL_BACKEND,
                                model_file=Config.MODEL_FILE, n_threads=Config.MODEL_THREADS,
                                n_ctx=Config.MODEL_CTX).load()
    except Exception as exc:  # noqa: BLE001 — sai token / không tải được model / thiếu thư viện thì dừng hẳn
        print(f"Failed to load model {Config.MODEL_ID}: {exc}", file=sys.stderr)
        sys.exit(1)
    log.info("Model loaded: backend=%s file=%s device=%s threads=%s (%s)", parser.backend, parser.model_file,
             parser.device, parser.n_threads, "causal" if parser.causal else "seq2seq")

    job_store = JobStore(db[Config.JOBS_COLLECTION])
    job_store.ensure_indexes()
    app = create_app(parser=parser, db=db, job_store=job_store)
    # Job đang chạy dở lúc tắt -> failed (interrupted); job còn trong hàng chờ thì chạy lại theo thứ tự
    pending = job_store.recover()
    for job in pending:
        app.job_runner.submit(job["_id"])
    if pending:
        log.info("Re-queued %d pending scheduling jobs", len(pending))
    # Port 8001 khớp Dockerfile và docker-compose. Debug (reloader + debugger Werkzeug) chỉ bật khi FLASK_DEBUG=1,
    # không bao giờ trong container (reloader sẽ nạp model hai lần).
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8001")),
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
        threaded=True,
    )


if __name__ == "__main__":
    main()
