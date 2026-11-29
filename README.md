# Employee Attendance & Analytics API

FastAPI + MongoDB 7.0 production backend implementing employee attendance tracking, manual regularization with an append-only audit trail, and analytics pipelines.

[![CI](https://github.com/tramakrishna3012/hrone-assignment/actions/workflows/ci.yml/badge.svg)](https://github.com/tramakrishna3012/hrone-assignment/actions/workflows/ci.yml)

**In two lines:** a stateless FastAPI service validates requests at the edge with Pydantic and applies pure, unit-tested business rules (IST shift dates, grace period, overtime, half-day); MongoDB enforces uniqueness with compound indexes and computes all analytics in aggregation pipelines (`$densify`, `$setWindowFields`).

**Try it:** `docker compose up --build`, then open http://localhost:8000/docs for the interactive Swagger UI.

## Requirements
- Python 3.11+
- MongoDB 6.0+ (Tested against MongoDB 7.0)

## Quickstart

```bash
# 1. Create and activate virtual environment
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. (Optional) Run local MongoDB via Docker
docker run -d -p 27017:27017 --name hrone-mongo mongo:7

# 4. Start the API server
uvicorn app.main:app --port 8000 --reload
```

Or run the API and MongoDB together: `docker compose up --build`.

### Tests

```bash
pip install -r requirements-dev.txt
pytest -q                                   # in-memory mongomock, no services needed
MONGO_TEST_URI=mongodb://localhost:27017 pytest -q   # also runs the aggregation-pipeline tests
```

CI runs the full suite against a MongoDB 7 service container on every push.

## Configuration
Configuration is injected via environment variables with safe local defaults:
- `MONGO_URI`: MongoDB connection string (default: `mongodb://localhost:27017`)
- `MONGO_DB`: Target database name (default: `attendance_db`)
- `API_KEY`: when set, `POST`/`PATCH` and `/admin/*` endpoints require the header `X-API-Key: <value>`; reads stay public. Leave unset for local development.

See `.env.example`. Dependencies are pinned in `requirements.txt` (compiled from `requirements.in` with `uv pip compile`).

## Architecture & Implementation Highlights
- **Single File Core (`app/main.py`)**: All application code, Pydantic edge validators, pure helper functions, database indexes, and API routes reside in `app/main.py`.
- **Startup Indexing**: All required indexes are created idempotently at startup (unique constraints on `emp_code` and `(emp_code, date)`, compound indexes for query sorting and department aggregations).
- **Pure MongoDB Aggregations**: All analytics endpoints (`/monthly`, `/summary`, `/late`, `/trend`) run entirely within MongoDB aggregation pipelines without Python-side loops.
- **Race Condition Immunity**:
  - Double punch-in requests for the same attendance date are serialized atomically by a compound unique index on `(emp_code, date)` yielding HTTP 409.
  - Concurrent punch-outs use atomic `find_one_and_update` on `{"punch_out": None}` to guarantee exactly one HTTP 200.
  - Regularizations use optimistic concurrency control on history length to prevent lost updates.
- **Business Rules Compliance (R1 - R10)**:
  - R1: IST timezone conversion, whole-second truncation, and overnight shift calendar boundary resolution.
  - R2: 10-minute late grace period evaluation before flooring minutes since shift start.
  - R3: Overtime calculation with >= 30-minute qualification threshold.
  - R4 & R8: Exact commercial decimal half-up rounding (`ROUND_HALF_UP`) for work hours and reporting rates.
  - R5: Half-day presence qualification (< 4.50 hours).
  - R7: Mon–Fri working days calendar with mid-month joiner date adjustments.
  - R9: Headcount inclusion for active employees with zero logs.
  - R10: Paginated index scans with total filter count.
- **Explain Verification**: `GET /admin/explain/{endpoint}` executes `executionStats` plans demonstrating `IXSCAN` coverage and zero `COLLSCAN`.

## Documentation
- `REVIEW.md`: Line-by-line defect review of the legacy starter code and resolution methodology.
- `DECISIONS.md`: Architectural rationale for indexing, concurrency handling, tie-breaking, and 100x scale strategy.
