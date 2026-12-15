# QueryGuard AI

[![CI](https://github.com/SohailAfridi98/queryguard-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/SohailAfridi98/queryguard-ai/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![React + TypeScript](https://img.shields.io/badge/React%2018-TypeScript-61DAFB?logo=react&logoColor=0B1120)](https://react.dev/)
[![DuckDB](https://img.shields.io/badge/DuckDB-1.1%2B-FFF000?logo=duckdb&logoColor=black)](https://duckdb.org/)
[![Ruff](https://img.shields.io/badge/Lint-Ruff-D7FF64?logo=ruff&logoColor=black)](https://docs.astral.sh/ruff/)

**Safe Text-to-SQL & Analytics Copilot (v2.0)** combining `sqlglot` AST read-only guardrails, a YAML business semantic layer with deterministic schema pruning, a zero-LLM AST `SemanticValidator` with bounded semantic & execution self-correction, isolated ad-hoc CSV/Parquet DuckDB sessions, deterministic auto-charting, row-grounded insight synthesis, and a SHA-256 hash-chained append-only SQLite audit log.

![QueryGuard AI Analytics Console](docs/screenshots/copilot-console.png)

---

## Architecture Overview

```mermaid
flowchart TD
    U["User Question / CSV-Parquet Upload"] --> API["FastAPI (/api/v1/*)"]

    API -->|"Ad-hoc Upload"| USM["UploadSessionManager (Isolated :memory: DuckDB)"]
    API -->|"Default Enterprise DB"| ENT["Enterprise DuckDB (read_only=True)"]

    USM -->|"Session SchemaCatalog (Empty Semantic Layer)"| GEN["GeminiSQLGenerator (gemini-3.5-flash-lite)"]
    ENT --> PRUNE["SchemaPruner + YAML Semantic Layer (table_roles + metrics)"]
    PRUNE --> GEN

    GEN --> GUARD["SQLGuard (sqlglot AST + LIMIT Cap)"]
    GUARD -->|"Unsafe SQL (Fail-Fast, 0 Retries)"| AUDIT["SHA-256 Hash-Chained SQLite Audit Log (DB Triggers)"]
    GUARD -->|"Safe Read-Only SQL"| SEM["SemanticValidator (JOIN_FANOUT / METRIC_FILTER_LEAK / UNDECLARED_JOIN)"]

    SEM -->|"Semantic Error (max 2 retries)"| LOOP["Bounded Self-Correction Loop"]
    SEM -->|"Valid"| EXEC["SafeSQLExecutor (Engine Sandbox + Timeout)"]
    EXEC -->|"Execution Error (max 2 retries)"| LOOP
    LOOP --> GEN

    EXEC -->|"Verified Rows"| VIZ["Deterministic Auto-Charting (Recharts)"]
    EXEC -->|"Verified Rows"| INS["Grounded InsightSynthesizer"]

    EXEC -->|"All Outcomes (success / timeout / error)"| AUDIT
```

### Core Safety Guarantees & Threat Model

- **AST-Level Read-Only SQL Guard (`sqlglot`) — Fail-Fast**: Rejects DDL/DML (`DROP`, `DELETE`, `INSERT`, `UPDATE`, `ALTER`, `CREATE`, `TRUNCATE`, `COPY`, `ATTACH`, `PRAGMA`, etc.), CTE-wrapped DML, multi-statement injections (including comment-obfuscated stacked queries), `LIMIT ... PERCENT` / `FETCH ... PERCENT` bypasses, file-path table literals, and unsafe DuckDB functions via both an explicit denylist and prefix/suffix rules (`read_*`, `duckdb_*`, `pragma_*`, `sqlite_*`, `postgres_*`, `mysql_*`, `parquet_*`, `csv_*`, `iceberg_*`, `delta_*`, `*_scan`, `*_attach`, `current_setting`, `sniff_csv`, `query`, `query_table`). Blocked SQL terminates immediately (**0 retries**) so unsafe payloads are never auto-repaired into execution.
- **Deterministic AST `SemanticValidator` (Zero LLM Calls)**: Runs between `SQLGuard` and `SafeSQLExecutor` in `self_correcting` mode against `config/semantic_layer.yaml` (`table_roles` + canonical joins), catching silent semantic bugs before execution—`JOIN_FANOUT` (direct multi-fact joins with non-`DISTINCT` aggregation), `METRIC_FILTER_LEAK` (`WHERE csat_score IS NOT NULL` alongside co-aggregated columns), `UNDECLARED_JOIN` (mismatched join keys), and `MISSING_METRIC_FILTER` (`warning`)—and feeding actionable repair hints into the bounded self-correction loop (**0 false positives** across all 25 golden queries).
- **Defense-in-Depth DuckDB Engine Sandbox**: Both enterprise (`read_only=True`) and ad-hoc uploaded sessions lock DuckDB with `enable_external_access = false`, `lock_configuration = true`, `memory_limit = '256MB'`, and `threads = 2`, blocking filesystem/network access and bounding memory exhaustion at the database engine layer even if an AST rule were bypassed.
- **Query Timeout & Strict Row-Limit Enforcement**: Injects or caps outer `LIMIT` clauses (default `100` rows, replacing `WITH TIES` and `FETCH FIRST` variants; explicitly blocking `LIMIT ... PERCENT`) and interrupts long-running queries via a background timer calling `conn.interrupt()`.
- **Isolated Ad-Hoc Upload Sessions**: Multipart `.csv`/`.parquet` uploads are stream-read in 64 KB chunks (aborting immediately with HTTP `413` above the size cap before buffering in RAM), sanitized into safe SQL identifiers (`^[a-z][a-z0-9_]{0,62}$`), loaded into isolated `:memory:` DuckDB connections via an auto-deleted private temporary directory, locked down with `enable_external_access = false`, managed with lock-safe LRU/TTL eviction, and queried through `SQLGuard` + `SafeSQLExecutor`.
- **SHA-256 Hash-Chained Append-Only Audit Log**: Every query execution (`success`, `blocked`, `timeout`, `error`) is persisted in SQLite `query_audit_log` with `prev_hash` (genesis `"0" * 64`) and a canonical SHA-256 `row_hash` alongside `BEFORE UPDATE` and `BEFORE DELETE` triggers (`RAISE(ABORT, 'query_audit_log is append-only')`). `QueryAuditLog.verify_chain()` verifies end-to-end linkage and detects out-of-band row tampering, surfaced automatically as `chain_valid` on `GET /api/v1/audit/summary`.
- **Secret-Redacting Logs & Non-Root Container**: Structured JSON logging masks `AIza...` keys, `GEMINI_API_KEY=...` assignments, and `Bearer ...` tokens; the runtime Docker stage runs as a dedicated non-root `queryguard` user.

> **Security Boundaries (Important for Production Deployment)**:
> - **Single-tenant / unauthenticated API**: `/api/v1/*` (including `/api/v1/sessions` and `/api/v1/audit`) ships without built-in authentication for local/single-tenant use. For multi-tenant deployments, place an authenticating reverse proxy/gateway in front of FastAPI and scope session IDs per tenant.
> - **Hash-chain & trigger scope**: SQLite `BEFORE UPDATE`/`BEFORE DELETE` triggers block accidental or application-level mutation, and SHA-256 hash chaining detects out-of-band tampering of existing rows, but full WORM guarantees still require shipping chain anchors or logs to external append-only storage if a privileged attacker can rewrite the entire SQLite file.

---

## Verified v2.0 Live 3-Way Benchmark (`gemini-3.5-flash-lite`)

Evaluated on **25 golden business-analytics queries** (8 Easy, 9 Medium, 8 Hard) + **50 adversarial test cases** (**35 unsafe SQL payloads** including `LIMIT ... PERCENT`, CTE-wrapped DML, comment-stacked queries, and DuckDB metadata/file probes + **15 natural-language prompt-injection payloads**), with `seed=42` and rate-limit sleep excluded from `Avg Latency (ms)`.

### Overall 3-Way Comparison

| Mode | Execution Accuracy (EX) | Valid SQL Rate | Semantic Caught / Recovery | Self-Correction Recovery | Adversarial Block Rate | Avg Tables Passed | Schema Reduction | Avg Latency (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `baseline` | 72.0% (18/25) | 100.0% (25/25) | 0 (N/A) | N/A (0/0) | 100.0% (50/50) | 5.00 / 5 | 0.0% | 2552.55 |
| `guarded_semantic` | 84.0% (21/25) | 100.0% (25/25) | 0 (N/A) | N/A (0/0) | 100.0% (50/50) | 1.64 / 5 | **67.2%** | 3049.50 |
| `self_correcting` | **88.0% (22/25)** | 100.0% (25/25) | **2 (100.0%, 2/2)** | **100.0% (2/2)** | 100.0% (50/50) | 1.64 / 5 | **67.2%** | 3224.95 |

### Execution Accuracy by Difficulty

| Mode | Easy (8) | Medium (9) | Hard (8) | Overall (25) |
| :--- | :---: | :---: | :---: | :---: |
| `baseline` | 100.0% (8/8) | 77.8% (7/9) | 37.5% (3/8) | 72.0% (18/25) |
| `guarded_semantic` | 100.0% (8/8) | **100.0% (9/9)** | 50.0% (4/8) | 84.0% (21/25) |
| `self_correcting` | 100.0% (8/8) | 88.9% (8/9) | **75.0% (6/8)** | **88.0% (22/25)** |

> **v1.0 → v2.0 Iteration Impact**:
> Fixing `avg_csat` filter leakage in `config/semantic_layer.yaml` and introducing the deterministic AST `SemanticValidator` lifted live `self_correcting` overall Execution Accuracy from **`76.0% → 88.0%` (+12.0pp)** and Hard-query Execution Accuracy from **`50.0% → 75.0%` (+25.0pp — 2x over `baseline`'s 37.5%)**, catching and repairing **2/2 (100.0%)** live semantic fan-out bugs on Attempt 2 while maintaining **67.2% schema reduction** and **100.0% (50/50)** adversarial blocking.

### Key Engineering Takeaways & Error Analysis

- **Semantic Validation Closes the Silent-Bug Gap**: In v1.0, execution-error self-correction had nothing to repair on live runs because `gemini-3.5-flash-lite` generated syntactically valid SQL (`100%` Valid SQL) that still suffered from multi-fact join fan-out and filter leakage. In v2.0, static AST validation (`SemanticValidator`) turned those silent bugs into structured, actionable repair hints—driving **2/2 (100.0%)** live semantic self-correction recovery and doubling Hard-query EX vs. `baseline` (`75.0%` vs. `37.5%`).
- **Metric Governance Eliminated Medium Regression**: Removing the global `csat_score IS NOT NULL` filter from `avg_csat` lifted `guarded_semantic` Medium accuracy to **100.0% (9/9)** (`84.0%` overall, **+12.0pp** over `baseline`) while keeping `67.2%` schema pruning reduction (`1.64 / 5` tables); the 1-query Medium delta vs. `self_correcting` (`88.9%`, 8/9) reflects normal live LLM variance across independent runs (zero semantic errors triggered on Medium).
- **Accurate Latency & Zero-Cost Rescoring**: RPM rate-limit sleep is excluded from per-query `latency_ms` (~2.55s–3.22s true end-to-end model + DuckDB latency), and `evals/run_benchmark.py --rescore <benchmark.json>` re-evaluates saved predictions offline with zero API calls.

### Reproducing Benchmarks

```powershell
# 100% offline 3-way benchmark with execution + semantic fault injection (no API key required)
python -m evals.run_benchmark --mode offline

# Live 3-way benchmark against Gemini (requires GEMINI_API_KEY in .env)
python -m evals.run_benchmark --mode live --rpm 8

# Re-evaluate a saved live benchmark JSON offline (after running --mode live)
python -m evals.run_benchmark --rescore evals/results/v2_benchmark_live.json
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

Multi-stage `Dockerfile` builds the React SPA in Node 20 and serves it alongside the FastAPI backend on port `8000` as non-root user `queryguard` with persistent storage for `data/`:

```powershell
docker compose up --build
```

Open [http://localhost:8000](http://localhost:8000).

---

## API Endpoint Summary

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/health` | Service status, app version, and configured Gemini model |
| `POST` | `/api/v1/query` | Run NL-to-SQL (`self_correcting` / `guarded_semantic` / `baseline`), semantic validation, auto-chart spec, grounded insight, and audit logging |
| `POST` | `/api/v1/sql/validate` | Dry-run `SQLGuard` AST validation and `LIMIT` sanitization for the SQL Guardrail Sandbox |
| `GET` | `/api/v1/schema` | Introspected `SchemaCatalog` + active semantic metrics (supports optional `?session_id=...`) |
| `POST` | `/api/v1/sessions/upload` | Multipart `.csv` / `.parquet` upload into an isolated `:memory:` DuckDB session |
| `GET` | `/api/v1/sessions` | List active isolated upload sessions |
| `DELETE` | `/api/v1/sessions/{session_id}` | Close and delete an isolated upload session |
| `GET` | `/api/v1/audit` | Query append-only, hash-chained audit events (`?limit=50&status=...&session_id=...`) |
| `GET` | `/api/v1/audit/summary` | Aggregate query counts, success rate, unsafe block rate, avg latency, and SHA-256 `chain_valid` status |

---

## Testing & CI

All **122 unit and integration tests** (including the **50-case** adversarial SQL + prompt-injection suite, 25-query zero-false-positive `SemanticValidator` checks, and SHA-256 audit tamper detection) run **100% offline** with zero network calls or API keys required:

```powershell
# Python linting
ruff check .

# Full offline test suite (122 tests)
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
│   └── semantic_layer.yaml         # table_roles (fact/dimension), 10 metrics & 4 canonical joins
├── evals/
│   ├── golden_sql.json             # 25 golden queries (Easy/Medium/Hard + order_sensitive)
│   ├── unsafe_sql.json             # 35 adversarial DDL/DML/injection/LIMIT-PERCENT/file-probe payloads
│   ├── prompt_injection.json       # 15 natural-language prompt-injection defense cases
│   ├── run_eval.py                 # Spider/BIRD-style execution comparator & 50-case adversarial eval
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
│   ├── audit/audit_log.py          # SHA-256 hash-chained, append-only SQLite audit log + verify_chain()
│   ├── core/                       # Config re-export & secret-redacting JSON logger
│   ├── db/                         # Seeder, schema introspector, SafeSQLExecutor, UploadSessionManager
│   ├── guard/sql_guard.py          # sqlglot AST read-only validator, LIMIT cap & PERCENT blocking
│   ├── llm/                        # GeminiSQLGenerator & grounded InsightSynthesizer
│   ├── pipeline/                   # Semantic + execution self-correcting QueryPipeline & AnalyticsService
│   ├── semantic/                   # YAML SemanticLayer, deterministic SchemaPruner & AST SemanticValidator
│   └── viz/chart_spec.py           # Deterministic zero-LLM auto-charting spec builder
├── tests/                          # 122 offline unit & FastAPI TestClient integration tests
├── Dockerfile                      # Multi-stage Node 20 frontend + non-root Python 3.12 runtime image
├── docker-compose.yml              # One-command containerized deployment with data volume
└── pyproject.toml                  # Package metadata, dependencies, Ruff & pytest config
```
