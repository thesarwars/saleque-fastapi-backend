# Saleque API

FastAPI backend for Saleque — a modular monolith with strict module boundaries.

## Prerequisites

- Python 3.14+
- [uv](https://docs.astral.sh/uv/) for package management
- Docker & Docker Compose (for local infrastructure)

## Setup

```bash
uv sync
cp .env.example .env
```

Edit `.env` for secrets you need locally (see [Environment](#environment)). The file is loaded by Docker Compose for `api` and `worker`; it is gitignored.

Generate a Fernet key for OAuth token encryption:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## Environment

| Variable | Notes |
|---|---|
| `POSTGRES_*` | Used to build `DATABASE_URL` when the override is unset (host-native API). |
| `DATABASE_URL` | Optional override on the host. Compose sets `POSTGRES_HOST=postgres` and clears `DATABASE_URL` so the app builds the URL from `POSTGRES_*`. |
| `REDIS_URL` | `redis://redis:6379/0` in Compose; `redis://localhost:6379/0` on the host. |
| `RESEND_API_KEY` | When set, transactional email uses [Resend](https://resend.com). Unset to use SMTP (Mailhog). |
| `EMAIL_FROM` | Verified sender domain in Resend (e.g. `support@yourdomain.com`). |
| `FRONTEND_URL` | Used in verification and password-reset links. |
| `JWT_SECRET`, `TOKEN_ENCRYPTION_KEY` | Required for auth; change defaults before any shared environment. |
| `GOOGLE_OAUTH_*` | Optional; Google sign-in when configured. |

## Run with Docker Compose (recommended)

Stack: **Postgres 18**, **Redis**, **Mailhog** (optional SMTP capture), **API** (hot-reload), **Celery worker**.

```bash
docker compose up
# same file:
docker compose -f docker-compose.local.yml up
```

On first start with `APP_ENV=local`, the API runs `alembic upgrade head`, then seeds built-in roles.

**Fresh database** (local data only):

```bash
docker compose down -v
docker compose up
```

| Service | Port | Purpose |
|---|---|---|
| Postgres | 5432 | Primary database (user/db/password: `saleque`) |
| Redis | 6379 | Cache, rate limits, Celery broker |
| API | 8000 | FastAPI — [http://localhost:8000/docs](http://localhost:8000/docs) |
| Mailhog Web | 8025 | Captured email UI (if using SMTP instead of Resend) |
| Mailhog SMTP | 1025 | SMTP when `RESEND_API_KEY` is unset |
| Worker | — | Celery (`email.*` tasks, etc.) |

### Infrastructure only (API on the host)

```bash
docker compose up -d postgres redis mailhog
uv run uvicorn app.main:app --reload --port 8000
```

Use `POSTGRES_HOST=localhost` and `REDIS_URL=redis://localhost:6379/0` in `.env`.

### Optional LocalStack (S3)

Requires a [LocalStack auth token](https://app.localstack.cloud) on current images:

```bash
export LOCALSTACK_AUTH_TOKEN=your-token
docker compose -f docker-compose.local.yml -f docker-compose.localstack.yml up -d localstack
```

### Troubleshooting

- **API hangs on startup** — `.env` has `DATABASE_URL=...@localhost` while the API runs in Docker. Unset `DATABASE_URL` in `.env` (use `POSTGRES_*` only); Compose sets `POSTGRES_HOST=postgres` and blanks `DATABASE_URL`.
- **Port 5432 in use** — Another Postgres on the host may own `5432`. Stop it, or change the Compose port mapping (e.g. `5433:5432`) and connect on `5433`.
- **Resend** — Domain and `EMAIL_FROM` must be verified in the Resend dashboard.

## Run locally (without Docker)

```bash
uv run uvicorn app.main:app --reload --port 8000
# or
uv run saleque-api
```

Run migrations if the API does not (non-local `APP_ENV`):

```bash
uv run alembic upgrade head
```

## API overview

| Prefix | Purpose |
|---|---|
| `/healthz`, `/readyz`, `/version` | Health and build info |
| `/api/internal/auth/*` | EPIC-01 auth (signup, login, refresh, logout, verify-email, OAuth, sessions, `GET /me`) |
| `/api/v1/*` | Customer API (modules added per epic) |
| `/api/backoffice/*` | Staff API (separate surface) |

Auth responses issue a short-lived **access token** (JWT) and a **refresh token** (HTTP-only cookie). Email verification returns tokens and profile fields so the client can sign the user in immediately.

## Background workers

Celery worker process (Compose service `worker`):

```bash
docker compose up -d worker
```

Tasks are registered under `app.workers.tasks` (e.g. `email.send_verification`, `email.send_password_reset`). After changing task modules, restart the worker.

## Database

- **IDs:** UUID v7 (`uuidv7()` in Postgres 18; `generate_uuid7()` in Python for ORM defaults).
- **RLS:** Row-level security on all app tables (ADR-0005). Each request sets `SET LOCAL` for `app.user_id`, `app.organization_id`, and `app.workspace_id` from the JWT. Auth bootstrap flows (signup, login, verify-email) use a temporary `app.rls_bypass`. See `app/db/rls.py`.
- **Profile helper:** `build_user_profile()` in `app/modules/auth/profile.py` — shared shape for `GET /api/internal/auth/me` and future profile APIs.

### Migrations

Single initial revision (squashed for local dev):

```bash
uv run alembic upgrade head
```

Files: `alembic/versions/001_initial_schema.py` (schema + RLS policies).

## Development

```bash
uv run ruff check .
uv run ruff format .
uv run mypy app/core/
uv run pytest
uv run pytest -m integration   # needs Postgres + Redis
```

## Project structure

See the **Backend Module Map** in the dev-docs repository (`product-notes/backend-modules.md`).

## Conventions

- Route handlers stay thin — business logic lives in `service.py`.
- Cross-module communication goes through service interfaces, not ORM models.
- Settings are loaded from environment via `app/core/config.py` (`pydantic-settings`).
