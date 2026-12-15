# QueryGuard AI

Safe Text-to-SQL & Analytics Copilot.

## Phase 0 Scope

Phase 0 establishes the project foundation and CI pipeline:
- `src/` package layout (`queryguard`) with `pyproject.toml`
- Pydantic settings (`Settings` / `get_settings`) with safe defaults
- Structured JSON logging with secret redaction (`AIza...`, `GEMINI_API_KEY`, `Bearer ...`)
- FastAPI service exposing `GET /health`
- Offline unit tests and GitHub Actions CI (`ruff` + `pytest`)

## Setup

```bash
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1

pip install -e ".[dev]"
cp .env.example .env
```

## Lint & Test

```bash
ruff check .
pytest -v
```

## Run

```bash
uvicorn queryguard.main:app --reload
```

Verify the service is healthy:

```bash
curl http://127.0.0.1:8000/health
```
