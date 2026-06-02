# Saleque API

FastAPI backend for Saleque — a modular monolith with strict module boundaries.

## Prerequisites

- Python 3.14+
- [uv](https://docs.astral.sh/uv/) for package management
- Docker & Docker Compose (for local infrastructure)

## Setup

```bash
# Install dependencies
uv sync

# Copy environment template
cp .env.example .env
```

## Run with Docker Compose (recommended)

Brings up Postgres, Redis, Mailhog, LocalStack S3, the API (hot-reload), and a Celery worker:

```bash
docker compose up
```

Individual services:

```bash
# Infrastructure only (run API outside Docker for faster iteration)
docker compose up -d postgres redis mailhog localstack

# Then run the API natively
uv run uvicorn app.main:app --reload --port 8000
```

| Service | Port | Purpose |
|---|---|---|
| Postgres | 5432 | Primary database |
| Redis | 6379 | Cache, rate-limit, event bus, Celery broker |
| Mailhog Web | 8025 | Email testing UI |
| Mailhog SMTP | 1025 | SMTP capture |
| LocalStack | 4566 | S3-compatible object store |
| API | 8000 | FastAPI application |

## Run locally (without Docker)

```bash
uv run uvicorn app.main:app --reload --port 8000
```

Or use the project script:

```bash
uv run saleque-api
```

## Health endpoints

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Liveness probe |
| `GET /readyz` | Readiness (Postgres + Redis ping) |
| `GET /version` | Git SHA and build time |

OpenAPI docs are available at [http://localhost:8000/docs](http://localhost:8000/docs).

## Development

```bash
# Lint
uv run ruff check .
uv run ruff format .

# Type check (strict on app/core/)
uv run mypy app/core/

# Tests
uv run pytest

# Integration tests (requires Postgres + Redis)
uv run pytest -m integration
```

## Migrations

```bash
uv run alembic upgrade head
```

Migrations are organized per module under `alembic/versions/<module>/` (added in EPIC-01+).

## Project structure

See the **Backend Module Map** in the dev-docs repository (`product-notes/backend-modules.md`) for the full layout.

## Conventions

- Route handlers stay thin — business logic lives in `service.py`.
- Cross-module communication goes through service interfaces, not ORM models.
- Settings are loaded from environment via `app/core/config.py`.
