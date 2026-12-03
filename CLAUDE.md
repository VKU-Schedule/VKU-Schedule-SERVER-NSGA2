# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Flask backend for the VKU timetable optimizer. A student picks courses and gives preferences; this service fetches every class of those courses from MongoDB and runs a DEAP-based NSGA-II search to return the top 5 class combinations. The LLM (VIT5) that turns the student's natural-language prompt into structured JSON is **not** in this repo. `/api/schedule` and `/api/reschedule` receive that already-parsed preference JSON as `prompt` / `parsed_prompt`.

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
# Swagger UI: http://localhost:8001/api-docs
python test_db_connection.py            # check the Mongo connection and the ly_courses contents
python -m app.demo                      # standalone NSGA-II run on the hard-coded fixtures in app/constant/constant_input_test.py
docker compose up --build               # uses .env, maps 8001:8001

# JSON v2 (app/scheduling) — tests need Python 3.12 and only requirements-dev.txt, no Mongo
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
```

- The root `requirements.txt` is an older pip freeze (torch/CUDA). Use `app/requirements.txt`.
- `app/main.py` binds `PORT` (default 8001, same as the Dockerfile, both compose files and `SCHEDULER_URL` of the Text Processing Service). Debug mode is off unless `FLASK_DEBUG=1`. The Dockerfile installs torch 2.6.0 CPU (2.1.0 has no Python 3.12 wheel); the root compose builds from it.
- Tests exist only for `app/scheduling/`, the validate endpoint, the v2 schedule endpoints (`tests/scheduling/`) and the class import sync (`tests/sync/`). No linter or formatter is configured.
- `app/constant/constant_input_test.py` imports `sympy`, so tests must not import it (sympy is not in `requirements-dev.txt`).
- `database/embedding/embedding_data.py` re-imports `data/input/Final_Dataset.xlsx` into Mongo. It **wipes `ly_courses` first** (`delete_many({})`), uses a relative path to the xlsx (run it from `database/embedding/`), and needs the repo root on `PYTHONPATH`. The normal path is now the admin import, which replaces the collection through `POST /internal/classes/import` (see `docs/class-sync.md`).

## Environment

`.env` (gitignored) must set `MONGO_URI`. The DB is `university_db` (hard-coded). The collection is `ly_courses` unless `CLASSES_COLLECTION` is set (`app/config/collections.py`); point it at a throwaway name to test imports without touching real data. When the app starts it connects to Mongo and loads the `all-MiniLM-L6-v2` SentenceTransformer onto `app.db` / `app.model`. Today the model is only used by the commented-out vector-search code in `schedule_api.py`.

## Architecture

- `app/main.py`: builds the Flask app, sets up Swagger (flasgger reads the YAML in each route's docstring, so keep those docstrings in sync when you change a request or response), and registers the blueprints under `/api`.
- `app/api/`
  - `search_api.py`: `POST /search-recommend` does a case-insensitive regex match on `course_name` / `sub_topic`.
  - `schedule_api.py`:
    - `POST /schedule`: each query is `"course_name @ sub_topic"`, and `@ sub_topic` is optional. Every query becomes an exact-match Mongo find, and the matching docs become `ClassInfo` objects grouped by course.
    - `POST /reschedule`: loads every class of `course_names`, then pins each non-failed course in `selected_classes` to its single chosen class, so NSGA-II only re-picks the failed courses.
  - `list_all_api.py`: debug dump of the whole collection.
  - `internal_api.py` (mounted at `/internal`, not routed by the gateway): `POST /internal/classes/import` replaces the whole class collection with the rows User Service just imported (`app/service/class_sync.py`: field mapping, embeddings, staging collection + atomic rename; an empty list → 400). Mapping and failure handling: `docs/class-sync.md`. Tests: `tests/sync/`.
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
  - `review` (§17.1): the LLM writes only `review.phrase`; the gateway fills `aspect`/`sentiment` from the SA service and sends per-lecturer counts as `review_stats` in the request. This repo never calls SA, Review or the LLM: it only normalizes, validates and solves. Mapping `review` to lecturers is the solver's job (Part B).
  - `relation` (§17.2): `same_day` / `different_day` / `before` between 2–4 selected courses (`same_day` = one day shared by all of them).
  - `model.py` (Part B): `ClassView` (one class with every normalized value precomputed, plus a (day, period) bitmask), `Problem` (courses × candidate classes; exact duplicate rows are merged; `pinned` courses keep one class), `build_problem()`.
  - `constraints.py` (Part B): the shared scorer. `Evaluator(problem, document)` compiles prefer/avoid into per-class 0/1 coefficients (unary), resolves `review` to `teacher` via `review_stats`, and evaluates `limit`/`relation` on the whole schedule. `evaluate(x) -> Score(conflicts, hard, soft, objectives)`; order is lexicographic (conflicts, H, P), scalar `10⁷·conflicts + 10⁵·H + P`. `explain(x)` gives per-constraint violations.
  - `topk.py`: greedy diverse top-k (schedules differ in ≥ d courses, d = 2 when ≥ 3 free courses).
  - `solvers/`: `bnb`, `cpsat` (exact, iterative diverse top-k), `sa`, `ga`, `nsga2_legacy` (faithful DEAP port of the v1 GA with the v2 scorer), `nsga2` (3 objectives, Deb feasibility rules, conflict repair). `SOLVERS[name](evaluator, k, budget, seed, time_limit)`. Metaheuristics don't re-evaluate a schedule they have already seen.
  - Data quirk: a class group that meets twice a week is stored as two rows; like v1, each row is treated as a separate class.
- `app/api/v2/schedule_api.py`: `POST /api/v2/schedule` and `/api/v2/reschedule` (body: `courses`, `preferences`, optional `review_stats`, `k`, `algorithm`, `time_limit`, `budget`, and `pinned` for reschedule). Default algorithm is `DEFAULT_ALGORITHM`, chosen in `docs/algorithm-comparison.md`. Response follows json_v2/design.md §10.
- `app/api/preferences_api.py`: `POST /api/preferences/validate` normalizes a v2 (or v1) document against the classes of `courses` (plus optional `review_stats`) and returns `{constraints, unsupported, warnings}` without scheduling.
- `tests/scheduling/conftest.py`: the sample candidate classes and `REVIEW_STATS`, plus `design_examples()`, which reads the E1–E41 / 12.2 JSON blocks straight from design.md. `examples.json` is generated from those blocks; `test_examples.py` fails if design.md and examples.json drift apart.
- `research/benchmark/`: Part B experiments, not shipped in Docker. `data/classes.json` is a read-only export of Mongo `ly_courses`; instances are self-contained JSON (classes + v2 document + synthetic `review_stats` + `pinned`). `results/` holds `runs*.csv`, `metrics.csv`, `summary.md`, `case_study.md`, charts.
- `app/demo.py`: an older standalone copy of the constraint logic, run against the fixtures. It is not used by the API, so edits to `constraints_service.py` don't carry over to it.
- `validation/` and `data/`: offline scripts and datasets (Excel cleaning, VIT5 training-data generation, a Gemini translation script). They are not part of the server or the Docker image.
- `app/mock/docs/`: API and UI/UX notes for the frontend. `app/mock/mock_*` hold sample responses.
