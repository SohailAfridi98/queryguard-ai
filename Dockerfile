# Stage 1: Build React + Vite frontend
FROM node:20-alpine AS frontend-builder

WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build

# Stage 2: Python 3.12 FastAPI + DuckDB runtime
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY config/ ./config/
COPY evals/ ./evals/

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir .

COPY --from=frontend-builder /frontend/dist ./frontend/dist

RUN useradd --create-home --shell /bin/sh queryguard \
    && mkdir -p /app/data \
    && chown -R queryguard:queryguard /app

USER queryguard

EXPOSE 8000

CMD ["uvicorn", "queryguard.main:app", "--host", "0.0.0.0", "--port", "8000"]
