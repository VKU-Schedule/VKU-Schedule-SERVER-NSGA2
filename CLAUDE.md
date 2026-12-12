# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Flask backend for the VKU timetable optimizer, called the **Scheduling Service** (root compose service `scheduling-service`, port 8001). A student picks courses and writes a Vietnamese prompt; this service turns the prompt into a JSON v2 document with the Qwen3-0.6B model (GGUF Q8_0 run by llama-cpp-python; `app/text/`, formerly the separate Text Processing Service in `VKU-Schudule-MODEL`, which is now only an archive), asks Guardrails / SA / Review Service over HTTP, then runs the v2 solver (CP-SAT) **in-process** on the classes in MongoDB and returns the top 5 class combinations. The older routes are still here: v1 `/api/schedule` and `/api/reschedule` (DEAP NSGA-II, already-parsed preference JSON as `prompt` / `parsed_prompt`) and v2 `/api/v2/schedule|reschedule` (JSON v2 body, no model).

Code comments, docstrings, log output and data (course names, days like "Thứ Sáu") are in Vietnamese.

## Research roadmap (read first)

This repo is being redesigned for a graduation thesis. **Read `docs/specs/README.md` before starting any work.** It holds the decisions already made, the status of each part, and the full plan:
- **Part A:** JSON Structure v2 for constraints. Spec in `docs/specs/json_v2/`; branch `feature/new_json_structure`. Implemented in `app/scheduling/` (T1–T11 done); waiting for review (T12).
- **Part A2:** `review` attribute and `relation` constraint kind (design.md §17, tasks stage 7). Validation, normalization and the 5 new n8n dataset types are done (T13–T18); scoring belongs to Part B.
- **Part B:** algorithm comparison. Spec in `docs/specs/algorithms/` (approved plan: `plan.md`); branch `feature/algorithm-comparison`. Scoring engine and 6 solvers in `app/scheduling/`, benchmark in `research/benchmark/`, report in `docs/algorithm-comparison.md`, API in `app/api/v2/`.

The rules:
- Each part follows `requirements.md` → `design.md` → `tasks.md`. Don't write code for a part until its spec is approved.
- Commit each finished piece with Conventional Commits, e.g. `docs(specs): …`, `feat(scheduling): …`.
- `/api/schedule` and `/api/reschedule` still run the v1 optimizer (`app/service/constraints_service.py`); `/api/v2/schedule` and `/api/v2/reschedule` run the v2 solvers. v1 stays until the frontend moves to v2.

## Commands

Run everything from the repo root. Imports are absolute (`from app...`), so the root must be on `PYTHONPATH`.

```bash
pip install -r app/requirements.txt     # runtime deps used by the app and Docker
python -m app.main                      # dev server, port 8001 (PORT env); FLASK_DEBUG=1 for debug mode
                                        # needs llama-cpp-python (pip install llama-cpp-python==0.3.38); downloads MODEL_ID from HF on first start, exits if it cannot load
# Swagger UI: http://localhost:8001/api-docs
python test_db_connection.py            # check the Mongo connection and the ly_courses contents
python -m app.demo                      # standalone NSGA-II run on the hard-coded fixtures in app/constant/constant_input_test.py
docker compose up --build               # uses .env, maps 8001:8001

# Tests — Python 3.12 and only requirements-dev.txt: no Mongo, no torch (fake model / fake downstream services)
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m pytest                                    # pytest.ini: testpaths=tests, pythonpath=.
.venv/bin/python -m pytest tests/scheduling/test_examples.py  # golden tests only
.venv/bin/python -m app.scheduling.schema --export docs/specs/json_v2/   # re-export schema.json + schema.inline.json
.venv/bin/python tests/scheduling/build_examples.py           # regenerate examples.json from design.md, then review git diff

# Part B benchmark (research/benchmark) — also needs requirements-research.txt; export needs MONGO_URI
uv pip install --python .venv/bin/python -r requirements-research.txt
.venv/bin/python -m research.benchmark.export_classes          # Mongo ly_courses (read-only) -> data/classes.json
.venv/bin/python -m research.benchmark.generate_instances      # -> instances/*.json (seed 2026; deletes old instances first)
.venv/bin/python -m research.benchmark.case_study --write-instances   # -> instances/case_*.json (run after generate_instances)
.venv/bin/python -m research.benchmark.run_benchmark           # all solvers × instances × seeds -> results/runs.csv (~1 h on 8 cores)
.venv/bin/python -m research.benchmark.run_benchmark --quick --out research/benchmark/results/quick.csv   # 1 seed smoke run
.venv/bin/python -m research.benchmark.analyze                 # reads results/runs*.csv -> summary.md, metrics.csv, *.png
.venv/bin/python -m research.benchmark.case_study              # -> results/case_study.md

# Compare the transformers and GGUF backends on the 80 gold sentences (needs torch + transformers + llama-cpp-python;
# gold_v2.json comes from the private VKU-Schedule-TRAIN-MODEL repo). Results: research/text_model/README.md
python -m research.text_model.compare_backends --gold PATH/gold_v2.json --threads 8
```

- The root `requirements.txt` is an older pip freeze (torch/CUDA). Use `app/requirements.txt`.
- `app/main.py` binds `PORT` (default 8001, same as the Dockerfile and both compose files). Debug mode is off unless `FLASK_DEBUG=1` (the reloader would load the model twice). The Dockerfile is multi-stage: the first stage compiles `llama-cpp-python` (PyPI has only an sdist) with `GGML_NATIVE=OFF` and a fixed baseline per arch (arm64 `armv8.2-a+dotprod`: Fargate Graviton2+, Apple M; amd64 AVX2/FMA), never `-march=native`; `GGML_CPU_ALL_VARIANTS` fails with bookworm's GCC 12 (`armv9.2-a+sme`); the runtime stage has no torch / transformers / compiler. It sets `HF_HOME=/code/.cache/huggingface` (mount a volume there so the ~610 MB GGUF is downloaded once) and `MODEL_ID`; the root compose builds from it.
- Tests: `app/scheduling/`, the validate endpoint, the v2 schedule endpoints (`tests/scheduling/`), the class import sync (`tests/sync/`), the async scheduling jobs (`tests/jobs/`, Mongo faked with `mongomock`) and the text pipeline (`tests/text/`, including runs through the real in-process CP-SAT solver and a check that `app/text/llm/schema.json` is byte-identical to `docs/specs/json_v2/schema.json`). No linter or formatter is configured.
- `app/constant/constant_input_test.py` imports `sympy`, so tests must not import it (sympy is not in `requirements-dev.txt`).
- `database/embedding/embedding_data.py` re-imports `data/input/Final_Dataset.xlsx` into Mongo (it still writes MiniLM embeddings and needs `sentence-transformers` installed by hand; the app no longer depends on it). It **wipes `ly_courses` first** (`delete_many({})`), uses a relative path to the xlsx (run it from `database/embedding/`), and needs the repo root on `PYTHONPATH`. The normal path is now the admin import, which replaces the collection through `POST /internal/classes/import` (see `docs/class-sync.md`).

## Environment

`.env` (gitignored) must set `MONGO_URI`. The DB is `university_db` (hard-coded). The collection is `ly_courses` unless `CLASSES_COLLECTION` is set (`app/config/collections.py`); point it at a throwaway name to test imports without touching real data. When the app starts it connects to Mongo (`app.db`) and loads the Qwen `ScheduleParser` (`app.pipeline.parser`; backend `llama_cpp` by default, `transformers` still works when torch + transformers are installed by hand). There is no embedding model any more (MiniLM was removed; class docs are stored without `embedding`) and no CORS (the API gateway owns it; a backend CORS header breaks the browser).

Text pipeline settings (`app/text/settings.py`, all optional):

| Env | Default | Meaning |
|---|---|---|
| `MODEL_ID` | `conanWinner/vku-schedule-qwen3-0.6b-GGUF` | HF repo (or local `.gguf` path), prompt → JSON v2 |
| `MODEL_BACKEND` | auto: `llama_cpp` when `MODEL_ID`/`MODEL_FILE` contains `gguf`, else `transformers` | `transformers` needs torch + transformers (not in the image) |
| `MODEL_FILE` | `*Q8_0.gguf` | glob of the file in the GGUF repo (must match exactly one) |
| `MODEL_THREADS`, `MODEL_CTX` | `os.cpu_count()`, 4096 | llama.cpp CPU threads / context |
| `HF_TOKEN` | — | only for a private model repo |
| `DEVICE`, `MAX_NEW_TOKENS` | llama_cpp: cpu (`cuda`/`metal` = offload all layers); transformers: cuda if available / 640 (Qwen) | generation |
| `GUARDRAILS_URL` | `http://guardrails:8002` | `POST /api/validate`; down → continue with `pipeline.guardrail.checked = false` |
| `SA_MODEL_URL` | `http://review-service:8083` | `POST /predict` (SA now lives in Review Service) |
| `REVIEW_SERVICE_URL` | `http://review-service:8083` | `GET /internal/reviews/lecturer-stats` |
| `SCHEDULER_ALGORITHM`, `SCHEDULE_K`, `SCHEDULER_TIME_LIMIT` | `cpsat`, 5, 10 s | solver options |
| `GUARDRAILS_TIMEOUT`, `SA_TIMEOUT`, `REVIEW_TIMEOUT` | 15, 10, 10 s | per HTTP call, capped by the time left |
| `REQUEST_BUDGET` | 170 s | one pipeline run (for a job: counted from when it starts running, not from submit); too little left for the solver → 503 `deadline_exceeded` |
| `MODEL_QUEUE_TIMEOUT` | 60 s | wait for the single-threaded model; longer → 503 `model_busy` |
| `JOB_WORKERS` | 1 | scheduling jobs run at the same time (1 = FIFO, no job waits on the model lock) |
| `JOBS_COLLECTION` | `scheduling_jobs` | Mongo collection (in `university_db`) holding jobs = the scheduling history |

`SCHEDULER_URL` / `SCHEDULER_TIMEOUT` are gone: the solver runs in-process and is bounded by `time_limit`.

## Architecture

- `app/main.py`: `create_app(parser=None, clients=None, db=None)` builds the Flask app (logger `app` with request ids), sets up one Swagger spec at `/api-docs` (flasgger reads the YAML in each route's docstring, so keep those docstrings in sync when you change a request or response), and registers the blueprints: v1/search/list/preferences under `/api`, v2 under `/api/v2`, internal under `/internal`, the text routes and the job routes. `main()` (`python -m app.main`) loads `.env`, connects to Mongo, loads the model, creates the `JobStore` (indexes, `recover()`, re-submits queued jobs) and runs the server. Tests call `create_app` with fakes.
- `app/text/` (copied from `VKU-Schudule-MODEL`, which stays untouched as an archive):
  - `routes.py`: `POST /api/scheduling/schedule` (`courses`, `prompt`), `POST /api/scheduling/reschedule` (+ `pinned`, optional saved `preferences` that skip Guardrails and the model), `POST /api/scheduling/parse` (prompt → doc only, for debugging, not routed by the gateway), `GET /health` (`status`, `model_loaded`, `model_id`, `model_backend`, `model_file`). These are synchronous and kept for debugging: the gateway routes none of them, the FEs use the jobs below.
  - `pipeline.py`: `SchedulingPipeline`: Guardrails → model → SA fills `aspect`/`sentiment` of each `review.phrase` → Review `review_stats` (only when the doc has a `review` and `use_reviews` is true, the default; `use_reviews: false` skips both calls and sends `reviews_disabled` so review constraints go to `unsupported`) → solver. Optional `weights` (`{CP-SAT key: 1–10}`, `vocab.validate_weights`) override the base weights for that run (`normalize._weight`). Response = solver v2 response + `prompt`, `parsed_prompt`, `pipeline`. When the model output fails the schema only in some constraints (e.g. an invented metric `gap_days`), `salvage()` keeps the valid ones (cleaned by `repair()`), appends the invalid ones so the solver lists them in `unsupported`, adds a warning and sets `pipeline.parser.steps` … `salvaged`; `parse_failed` only when nothing valid is left. Errors: 400 bad body, 422 `prompt_blocked` / `parse_failed`, 503 `model_not_loaded` / `model_busy` / `deadline_exceeded`.
  - `clients.py`: `ServiceClients`: HTTP calls to Guardrails / SA / Review (forwarding `X-Request-Id`); `schedule()` calls `app.api.v2.schedule_api._solve` directly (needs an app context for `current_app.db`): status ≥ 400 → `SchedulerRejected` (returned as is), an exception → `UpstreamError("scheduler")` → 502.
  - `request_id.py`: `X-Request-Id` from the gateway (or a new uuid) in every log line of logger `app`; outside a request (job worker) it uses the id set by `use_request_id`.
  - `llm/parser.py` (`ScheduleParser`, one prompt at a time behind a lock; `llama_cpp` backend builds the Qwen3 chat-template string itself (`chat_prompt`, thinking off) and decodes greedily, stopping at `<|im_end|>`; `transformers` backend is the original code), `llm/postprocess.py` + `llm/schema.json`: vendored from `VKU-Schedule-TRAIN-MODEL`; `schema.json` must stay byte-identical to `docs/specs/json_v2/schema.json` (a test checks it).
- `app/jobs/` (async scheduling + history, see `docs/scheduling-jobs.md`): `POST /api/scheduling/jobs` (`type` schedule|reschedule + the sync body; validated at once, 202 `{id, position}`), `GET /api/scheduling/jobs[/<id>]` (own jobs by `X-User-Id`), `GET /api/admin/scheduling/jobs[/<id>]` (all jobs, `X-User-Role` ADMIN; filters `status`, `type`, `user`). The gateway routes these.
  - `store.py`: `JobStore` over Mongo `JOBS_COLLECTION` (no pymongo import): queued → running (`step`) → succeeded (`result` = the sync response) | failed (`error {status, code, message, body}`); `recover()` at startup marks running jobs `interrupted` and returns queued ones to re-submit; `to_json` builds the API shape.
  - `runner.py`: `JobRunner`, a `ThreadPoolExecutor(JOB_WORKERS)`; runs `pipeline.run(..., progress=store.set_step)` in an app context with the job's request id and maps errors like `app/text/routes._run`. `create_app(job_store=..., job_executor=...)`; without a store the job routes return 503.
- `app/api/`
  - `search_api.py`: `POST /search-recommend` does a case-insensitive regex match on `course_name` / `sub_topic`.
  - `schedule_api.py`:
    - `POST /schedule`: each query is `"course_name @ sub_topic"`, and `@ sub_topic` is optional. Every query becomes an exact-match Mongo find, and the matching docs become `ClassInfo` objects grouped by course.
    - `POST /reschedule`: loads every class of `course_names`, then pins each non-failed course in `selected_classes` to its single chosen class, so NSGA-II only re-picks the failed courses.
  - `list_all_api.py`: debug dump of the whole collection.
  - `internal_api.py` (mounted at `/internal`, not routed by the gateway): `POST /internal/classes/import` replaces the whole class collection with the rows User Service just imported (`app/service/class_sync.py`: field mapping, staging collection + atomic rename; an empty list → 400; no embeddings: `_encoder()` returns None). Mapping and failure handling: `docs/class-sync.md`. Tests: `tests/sync/`.
- `app/model/Class_Info.py`: the `ClassInfo` dataclass. Mongo fields are English (`course_name`, `class_index`, `day`, `periods`, `area`, `room`, ...), mapped from the Vietnamese Excel columns in `embedding_data.py`.
- `app/service/constraints_service.py`: the optimizer.
  - **Encoding:** an individual is a list of ints, one gene per course. Each gene is the index of the chosen class in that course's list.
  - **Objective:** `evaluate` returns a single objective, `weights=(-1.0,)`, so lower is better. Even though it uses `selNSGA2` / `sortNondominated`, it is effectively single-objective.
  - **Hard constraint:** any `(day, period)` overlap returns `inf`.
  - **Soft constraints:** each preference key maps to a scorer in `CONSTRAINT_FUNCTIONS`. Scorers return negative values for liked matches (`like: true`) and positive values for disliked ones. The magnitude is scaled by `PRIORITY_WEIGHTS` in `app/constant/constant_of_schedule.py`.
  - **Preference JSON shape:** `{"defaults": {...}, "periods": [{"day": {"value": "Thứ Sáu", ...}, <constraint keys>...}]}`.
    - Each `periods` entry applies only to classes on its day ("Cả tuần" or no day means all days), and its score is multiplied by 2.
    - `defaults` apply only to (course, day) pairs that no period entry has already handled for the same key.
    - See `app/constant/constant_input_test.py` for a full example.
  - **Keys:** some differ from their function names. `"period"` maps to `periods()` and `"class"` maps to `class_name()`. `class_name` handles teacher (via `fuzzy_name_match`) and class-group preferences, optionally scoped to one course by `name`.
  - **Missing scorer:** `subject_count` has a scorer and a weight but no entry in `CONSTRAINT_FUNCTIONS`, so the key is currently ignored.
  - **GA settings:** fixed seed (`random.seed(42)`), population 30, 50 generations, `eaMuPlusLambda`. A single-course request skips the GA and scores every class directly.
  - **Module-level DEAP state:** `creator.create(...)` and the shared `toolbox` live at module scope. `run_nsga_ii` re-registers the toolbox on every request. That is not safe under concurrent requests.
- `app/scheduling/` (JSON v2, Part A). Spec: `docs/specs/json_v2/design.md`; section numbers below refer to it.
  - `vocab.py`: the single source of the vocabulary: attributes, metrics, levels and weights (6.5), period times (7.1), sessions (7.2), day/language/area aliases, unknown data values (6.7). Alias keys are stored "folded" (no diacritics, lowercase, no spaces).
  - `schema.py`: Pydantic models (the `Filter` model is generated from `vocab.ATTRIBUTES`), `parse_document()` with per-constraint validation V1–V13 (a bad constraint goes to `unsupported`, a document-level error raises `DocumentError` → 400), and JSON Schema export.
  - `normalize.py`: surface value → canonical value, course/teacher matching against the selected courses' classes, and `normalize_document()` (course → scope, weights, more-specific-wins `exclude`, contradiction warnings). Also helpers that read class data (`class_day_code`, `class_area`, ...), which Part B's scorer will use.
  - `v1_adapter.py`: v1 `defaults`/`periods` → v2 (design 12.1); `parse_document` calls it automatically.
  - `review` (§17.1): the LLM writes only `review.phrase`; `app/text/pipeline.py` fills `aspect`/`sentiment` from the SA service and passes per-lecturer counts as `review_stats` to the solver. `app/scheduling/` itself never calls SA, Review or the LLM: it only normalizes, validates and solves. Mapping `review` to lecturers is the solver's job (Part B).
  - `relation` (§17.2): `same_day` / `different_day` / `before` between 2–4 selected courses (`same_day` = one day shared by all of them).
  - `model.py` (Part B): `ClassView` (one class with every normalized value precomputed, plus a (day, period) bitmask), `Problem` (courses × candidate classes; exact duplicate rows are merged; `pinned` courses keep one class; a non-pinned course with at least one scheduled class drops its unscheduled ones, design 6.7), `build_problem()`.
  - `constraints.py` (Part B): the shared scorer. `Evaluator(problem, document)` compiles prefer/avoid into per-class 0/1 coefficients (unary), resolves `review` to `teacher` via `review_stats`, and evaluates `limit`/`relation` on the whole schedule. `evaluate(x) -> Score(conflicts, hard, soft, objectives)`; order is lexicographic (conflicts, H, P), scalar `10⁷·conflicts + 10⁵·H + P`. `explain(x)` gives per-constraint violations.
  - `topk.py`: greedy diverse top-k (schedules differ in ≥ d courses, d = 2 when ≥ 3 free courses).
  - `solvers/`: `bnb`, `cpsat` (exact, iterative diverse top-k), `sa`, `ga`, `nsga2_legacy` (faithful DEAP port of the v1 GA with the v2 scorer), `nsga2` (3 objectives, Deb feasibility rules, conflict repair). `SOLVERS[name](evaluator, k, budget, seed, time_limit)`. Metaheuristics don't re-evaluate a schedule they have already seen.
  - Data quirk: a class group that meets twice a week is stored as two rows; like v1, each row is treated as a separate class.
- `app/api/v2/schedule_api.py`: `POST /api/v2/schedule` and `/api/v2/reschedule` (body: `courses`, `preferences`, optional `review_stats`, `weights`, `reviews_disabled`, `k`, `algorithm`, `time_limit`, `budget`, and `pinned` for reschedule). Default algorithm is `DEFAULT_ALGORITHM`, chosen in `docs/algorithm-comparison.md`. Response follows json_v2/design.md §10.
- `app/api/preferences_api.py`: `POST /api/preferences/validate` normalizes a v2 (or v1) document against the classes of `courses` (plus optional `review_stats`) and returns `{constraints, unsupported, warnings}` without scheduling.
- `tests/scheduling/conftest.py`: the sample candidate classes and `REVIEW_STATS`, plus `design_examples()`, which reads the E1–E41 / 12.2 JSON blocks straight from design.md. `examples.json` is generated from those blocks; `test_examples.py` fails if design.md and examples.json drift apart.
- `research/benchmark/`: Part B experiments, not shipped in Docker. `data/classes.json` is a read-only export of Mongo `ly_courses`; instances are self-contained JSON (classes + v2 document + synthetic `review_stats` + `pinned`). `results/` holds `runs*.csv`, `metrics.csv`, `summary.md`, `case_study.md`, charts.
- `app/demo.py`: an older standalone copy of the constraint logic, run against the fixtures. It is not used by the API, so edits to `constraints_service.py` don't carry over to it.
- `validation/` and `data/`: offline scripts and datasets (Excel cleaning, VIT5 training-data generation, a Gemini translation script). They are not part of the server or the Docker image.
- `app/mock/docs/`: API and UI/UX notes for the frontend. `app/mock/mock_*` hold sample responses.
