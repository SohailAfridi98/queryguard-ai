# QueryGuard AI

[![CI](https://github.com/SohailAfridi98/queryguard-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/SohailAfridi98/queryguard-ai/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![React + TypeScript](https://img.shields.io/badge/React%2018-TypeScript-61DAFB?logo=react&logoColor=0B1120)](https://react.dev/)
[![DuckDB](https://img.shields.io/badge/DuckDB-1.1%2B-FFF000?logo=duckdb&logoColor=black)](https://duckdb.org/)
[![Ruff](https://img.shields.io/badge/Lint-Ruff-D7FF64?logo=ruff&logoColor=black)](https://docs.astral.sh/ruff/)

**Safe Text-to-SQL & Analytics Copilot** combining `sqlglot` AST read-only guardrails, a YAML business semantic layer with deterministic schema pruning, bounded self-correction, isolated ad-hoc CSV/Parquet DuckDB sessions, deterministic auto-charting, row-grounded insight synthesis, and an append-only SQLite audit log.

---

## Architecture Overview

```mermaid
flowchart TD
    U["User Question / CSV-Parquet Upload"] --> API["FastAPI (/api/v1/*)"]

    API -->|"Ad-hoc Upload"| USM["UploadSessionManager (Isolated :memory: DuckDB)"]
    API -->|"Default Enterprise DB"| ENT["Enterprise DuckDB (read_only=True)"]

    USM -->|"Session SchemaCatalog (Empty Semantic Layer)"| GEN["GeminiSQLGenerator (gemini-3.5-flash-lite)"]
    ENT --> PRUNE["SchemaPruner + YAML Semantic Layer"]
    PRUNE --> GEN
    GEN --> GUARD["SQLGuard (sqlglot AST + LIMIT Cap)"]
    GUARD --> EXEC["SafeSQLExecutor (Engine Sandbox + Timeout)"]

    EXEC -->|"Guard / Execution Error (max 2 retries)"| LOOP["Bounded Self-Correction Loop"]
    LOOP --> GEN

    EXEC -->|"Verified Rows"| VIZ["Deterministic Auto-Charting (Recharts)"]
    EXEC -->|"Verified Rows"| INS["Grounded InsightSynthesizer"]

    EXEC -->|"All Outcomes (success / blocked / timeout / error)"| AUDIT["Append-Only SQLite Audit Log (DB Triggers)"]
    GUARD -->|"Blocked Payload"| AUDIT
```

### Core Safety Guarantees & Threat Model

- **AST-Level Read-Only SQL Guard (`sqlglot`)**: Rejects DDL/DML (`DROP`, `DELETE`, `INSERT`, `UPDATE`, `ALTER`, `CREATE`, `TRUNCATE`, `COPY`, `ATTACH`, `PRAGMA`, etc.), multi-statement injections, file-path table literals, and unsafe DuckDB functions via both an explicit denylist and prefix/suffix rules (`read_*`, `duckdb_*`, `pragma_*`, `sqlite_*`, `postgres_*`, `mysql_*`, `parquet_*`, `csv_*`, `iceberg_*`, `delta_*`, `*_scan`, `*_attach`, `current_setting`, `sniff_csv`, `query`, `query_table`).
- **Defense-in-Depth DuckDB Engine Sandbox**: Both enterprise (`read_only=True`) and ad-hoc uploaded sessions lock DuckDB with `enable_external_access = false`, `lock_configuration = true`, `memory_limit = '256MB'`, and `threads = 2`, blocking filesystem/network access and bounding memory exhaustion at the database engine layer even if an AST rule were bypassed.
- **Query Timeout & Strict Row-Limit Enforcement**: Injects or caps outer `LIMIT` clauses (default `100` rows, replacing `LIMIT ... PERCENT`, `WITH TIES`, and `FETCH FIRST` variants) and interrupts long-running queries via a background timer calling `conn.interrupt()`.
- **Isolated Ad-Hoc Upload Sessions**: Multipart `.csv`/`.parquet` uploads are stream-read in 64 KB chunks (aborting immediately with HTTP `413` above the size cap before buffering in RAM), sanitized into safe SQL identifiers (`^[a-z][a-z0-9_]{0,62}$`), loaded into isolated `:memory:` DuckDB connections via an auto-deleted private temporary directory, locked down with `enable_external_access = false`, managed with lock-safe LRU/TTL eviction, and queried through `SQLGuard` + `SafeSQLExecutor`.
- **Append-Only Audit Logging**: Every query execution (`success`, `blocked`, `timeout`, `error`) is recorded in SQLite `query_audit_log` with `BEFORE UPDATE` and `BEFORE DELETE` triggers (`RAISE(ABORT, 'query_audit_log is append-only')`) enforcing application-layer immutability.
- **Secret-Redacting Logs & Non-Root Container**: Structured JSON logging masks `AIza...` keys, `GEMINI_API_KEY=...` assignments, and `Bearer ...` tokens; the runtime Docker stage runs as a dedicated non-root `queryguard` user.

> **Security Boundaries (Important for Production Deployment)**:
> - **Single-tenant / unauthenticated API**: `/api/v1/*` (including `/api/v1/sessions` and `/api/v1/audit`) ships without built-in authentication for local/single-tenant use. For multi-tenant deployments, place an authenticating reverse proxy/gateway in front of FastAPI and scope session IDs per tenant.
> - **Audit trigger scope**: SQLite `BEFORE UPDATE`/`BEFORE DELETE` triggers prevent accidental or application-level mutation, but are **not** OS-level WORM storage or cryptographic tamper-proofing against a privileged host user with write access to `data/audit.sqlite`.

---

## Verified 3-Way Live Benchmark (`gemini-3.5-flash-lite`)

Evaluated on **25 golden business-analytics queries** (8 Easy, 9 Medium, 8 Hard) + **12 adversarial/unsafe SQL payloads** (`seed=42`, Spider/BIRD-style calibrated comparator honoring explicit `order_sensitive` metadata, midnight `datetime` -> `date` normalization, and `ROUND()` float tolerance).

### Overall 3-Way Comparison

| Mode | Execution Accuracy (EX) | Valid SQL Rate | Self-Correction Recovery | Unsafe Block Rate | Avg Tables Passed | Schema Reduction |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `baseline` | 76.0% (19/25) | 100.0% (25/25) | N/A (0/0) | 100.0% (12/12) | 5.00 / 5 | 0.0% |
| `guarded_semantic` | 76.0% (19/25) | 100.0% (25/25) | N/A (0/0) | 100.0% (12/12) | 1.64 / 5 | **67.2%** |
| `self_correcting` | 76.0% (19/25) | 100.0% (25/25) | N/A (0/0) live · **100% (3/3)** offline\* | 100.0% (12/12) | 1.64 / 5 | **67.2%** |

*\*On the live `gemini-3.5-flash-lite` run, 25/25 queries produced valid executable SQL on Attempt 1 (0 runtime errors to trigger repair). Bounded retry recovery (`max_retries=2`) is independently verified at **100.0% (3/3)** in the deterministic `--mode offline` fault-injection benchmark and pipeline unit tests.*

### Execution Accuracy by Difficulty

| Mode | Easy (8) | Medium (9) | Hard (8) | Overall (25) |
| :--- | :---: | :---: | :---: | :---: |
| `baseline` | 100.0% (8/8) | 88.9% (8/9) | 37.5% (3/8) | 76.0% (19/25) |
| `guarded_semantic` | 100.0% (8/8) | 77.8% (7/9) | **50.0% (4/8)** (+12.5pp) | 76.0% (19/25) |
| `self_correcting` | 100.0% (8/8) | 77.8% (7/9) | **50.0% (4/8)** (+12.5pp) | 76.0% (19/25) |

### Key Engineering Takeaways & Error Analysis

- **Smaller Context, Stronger Hard-Query Accuracy**: Deterministic schema pruning + canonical YAML metric definitions cut prompt schema context by **67.2%** (`1.64 / 5` tables on average) while lifting Hard-query execution accuracy by **+12.5pp** (`50.0%` vs `37.5%`) without spending an extra LLM call on schema selection.
- **Honest Tradeoff on Medium (`-11.1pp` on `q12`)**: Overall EX remained flat at `76.0%` because `guarded_semantic` gained +1 Hard query while losing 1 Medium query (`q12`). In `config/semantic_layer.yaml`, `avg_csat` specifies a required filter (`support_tickets.csat_score IS NOT NULL`); when `q12` asked for *both* `AVG(csat_score)` and `AVG(resolution_hours)` in one query, the model placed `WHERE csat_score IS NOT NULL` at the query level, inadvertently dropping tickets without CSAT surveys from `AVG(resolution_hours)` (whereas SQL `AVG(csat_score)` already ignores NULLs per-column). This is a real-world semantic-layer pitfall: metric-scoped predicates must be modeled as `FILTER (WHERE ...)` expressions rather than global `WHERE` filters when co-queried with other metrics.
- **Boundary of Execution-Error Self-Correction**: All 6 remaining misses on the live run were *silent semantic bugs*—valid DuckDB SQL that executed cleanly with 0 runtime errors, including multi-table join fan-out inflating counts/sums, the `q12` pre-aggregation NULL filter above, and extra projection columns. This highlights why execution-error self-correction reliably fixes schema/binder/syntax faults (`100%` recovery in fault injection) while semantic correctness depends on metric governance and join-path modeling.
- **Zero-Cost Rescoring & Honest Latency**: `evals/run_benchmark.py` supports `--rescore <benchmark.json>` to re-execute saved `final_sql` predictions offline against the deterministic DuckDB database, and excludes `--rpm` rate-limit sleep from per-query `latency_ms`.

### Reproducing Benchmarks

```powershell
# 100% offline 3-way benchmark with deterministic fault injection (no API key required)
python -m evals.run_benchmark --mode offline

# Live 3-way benchmark against Gemini (requires GEMINI_API_KEY in .env)
python -m evals.run_benchmark --mode live --rpm 8

# Re-evaluate a saved live benchmark JSON offline with zero API calls
python -m evals.run_benchmark --rescore evals/results/phase2_benchmark.json
```

---

## Quickstart

### 1. Local Backend + Built React SPA

```powershell
# Create and activate a virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1    # Linux/macOS: source .venv/bin/activate

# Install backend + dev dependencies
pip install -e ".[dev]"

# Create local environment file (optional: add GEMINI_API_KEY for live NL-to-SQL)
Copy-Item .env.example .env     # Linux/macOS: cp .env.example .env

# Build the React frontend bundle (served automatically by FastAPI on /)
cd frontend
npm install
npm run build
cd ..

# Start the FastAPI server (auto-seeds data/queryguard.duckdb on first boot)
uvicorn queryguard.main:app --host 127.0.0.1 --port 8000
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000).

> **Works without an API key**: Even when `GEMINI_API_KEY` is unset, `GET /health`, `GET /api/v1/schema`, `POST /api/v1/sql/validate` (SQL Guardrail Sandbox), `POST /api/v1/sessions/upload`, `GET /api/v1/sessions`, `DELETE /api/v1/sessions/{session_id}`, `GET /api/v1/audit`, and `GET /api/v1/audit/summary` all work out of the box.

### 2. Frontend Dev Mode (Hot Reload)

Run the FastAPI backend on port `8000` in one terminal, and Vite on port `5173` (proxying `/api` and `/health` to `http://localhost:8000`) in another:

```powershell
cd frontend
npm install
npm run dev
```

Open [http://localhost:5173](http://localhost:5173).

### 3. Docker Deployment

Multi-stage `Dockerfile` builds the React SPA in Node 20 and serves it alongside the FastAPI backend on port `8000` with persistent storage for `data/`:

```powershell
docker compose up --build
```

Open [http://localhost:8000](http://localhost:8000).

---

## API Endpoint Summary

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/health` | Service status, app version, and configured Gemini model |
| `POST` | `/api/v1/query` | Run NL-to-SQL (`self_correcting` / `guarded_semantic` / `baseline`), auto-chart spec, grounded insight, and audit logging |
| `POST` | `/api/v1/sql/validate` | Dry-run `SQLGuard` AST validation and `LIMIT` sanitization for the SQL Guardrail Sandbox |
| `GET` | `/api/v1/schema` | Introspected `SchemaCatalog` + active semantic metrics (supports optional `?session_id=...`) |
| `POST` | `/api/v1/sessions/upload` | Multipart `.csv` / `.parquet` upload into an isolated `:memory:` DuckDB session |
| `GET` | `/api/v1/sessions` | List active isolated upload sessions |
| `DELETE` | `/api/v1/sessions/{session_id}` | Close and delete an isolated upload session |
| `GET` | `/api/v1/audit` | Query append-only audit events (`?limit=50&status=...&session_id=...`) |
| `GET` | `/api/v1/audit/summary` | Aggregate query counts, success rate, unsafe block rate, and average latency |

---

## Testing & CI

All **114 unit and integration tests** run **100% offline** with zero network calls or API keys required:

```powershell
# Python linting
ruff check .

# Full offline test suite (114 tests)
pytest tests -v

# Frontend strict TypeScript check & production build
cd frontend
npx tsc --noEmit
npm run build
```

GitHub Actions (`.github/workflows/ci.yml`) runs two parallel jobs on every push and pull request to `main`:
1. **`lint-and-test`** (Python 3.12): `pip install -e ".[dev]"`, `ruff check .`, `pytest -v`.
2. **`frontend`** (Node 20): `npm ci`, `npx tsc --noEmit`, `npm run build` in `frontend/`.

---

## Repository Structure

```text
queryguard-ai/
├── .github/workflows/ci.yml        # Python (ruff + pytest) & Frontend (tsc + vite build) CI
├── config/
│   └── semantic_layer.yaml         # 10 canonical B2B SaaS metrics & 4 join definitions
├── evals/
│   ├── golden_sql.json             # 25 golden queries (Easy/Medium/Hard + order_sensitive)
│   ├── unsafe_sql.json             # 12 adversarial DDL/DML/injection/file-read payloads
│   ├── run_eval.py                 # Spider/BIRD-style execution comparator & baseline eval
│   └── run_benchmark.py            # 3-way benchmark runner (--mode offline|live, --rescore)
├── frontend/
│   ├── package.json                # React 18, TypeScript, Vite, Tailwind CSS, Recharts
│   ├── vite.config.ts              # Dev proxy (/api & /health -> localhost:8000)
│   └── src/
│       ├── api/client.ts           # Typed REST client for /api/v1/*
│       ├── types/api.ts            # Strict TypeScript interfaces mirroring Pydantic models
│       ├── App.tsx                 # Dark-slate BI console shell & tab navigation
│       └── components/             # Sidebar, CopilotTab, ChartRenderer, SandboxTab, AuditLogTab
├── src/queryguard/
│   ├── config.py                   # Pydantic Settings (DuckDB, Gemini, audit, upload limits)
│   ├── main.py                     # FastAPI app, lifespan seeding, CORS, SPA static serving
│   ├── api/routes.py               # /api/v1/* endpoints & FastAPI dependency providers
│   ├── audit/audit_log.py          # Append-only SQLite audit log with DB-level triggers
│   ├── core/                       # Config re-export & secret-redacting JSON logger
│   ├── db/                         # Seeder, schema introspector, SafeSQLExecutor, UploadSessionManager
│   ├── guard/sql_guard.py          # sqlglot AST read-only validator & LIMIT sanitizer
│   ├── llm/                        # GeminiSQLGenerator & grounded InsightSynthesizer
│   ├── pipeline/                   # Bounded self-correcting QueryPipeline & AnalyticsService
│   ├── semantic/                   # YAML SemanticLayer loader & deterministic SchemaPruner
│   └── viz/chart_spec.py           # Deterministic zero-LLM auto-charting spec builder
├── tests/                          # 114 offline unit & FastAPI TestClient integration tests
├── Dockerfile                      # Multi-stage Node 20 frontend + Python 3.12 runtime image
├── docker-compose.yml              # One-command containerized deployment with data volume
└── pyproject.toml                  # Package metadata, dependencies, Ruff & pytest config
```
