"""Tests for the outbound Google Calendar sync worker (EPIC-19 / STORY-072, T9).

All DB-touching tests connect to the real Postgres instance (mirrors
``tests/workers/test_recurring_tasks.py``) — the idempotency guarantee hinges
on the real partial UNIQUE index ``uq_calendar_events_sync_task_user_active``
(migration 030) plus the FORCE ROW LEVEL SECURITY policies on
``calendar_connections`` / ``calendar_events_sync`` / ``tasks`` (migrations
029/030, R2/R1), which cannot be faithfully proven with a fully-mocked
session. The Google Calendar HTTP client is fully mocked (via monkeypatching
``app.modules.calendar.service.get_google_calendar_client``) — no network.

Covers
------
- Create (task w/ connected assignee) -> ``insert_event`` called once,
  mapping row created (status=synced, google_event_id set).
- Update (due_at changed) -> ``update_event`` called on the SAME
  google_event_id, no new mapping row.
- Complete -> ``delete_event`` called + mapping soft-deleted (deleted_at set,
  row never hard-deleted).
- Delete (soft-deleted task; the assignee is supplied as the caller-side
  fallback, mirroring the task API's delete route) -> ``delete_event`` called
  + mapping soft-deleted.
- Replay with UNCHANGED task state -> idempotent: no duplicate mapping row,
  and the unchanged-hash short-circuit means NO redundant Google API call at
  all (not even ``update_event``).
- Assignee has NO calendar connection -> no Google call, no mapping row
  (no-op).
- Expired access token -> ``refresh_access_token`` is called BEFORE the event
  op, and the new access/refresh token are persisted Fernet-encrypted;
  unrelated connection columns (scopes) are NOT clobbered by the refresh.
- R4 isolation: mappings/connections are queried under RLS bypass with
  EXPLICIT user_id/workspace_id filters — a second, fully independent
  workspace+user+connection is seeded and asserted untouched by a sync in
  the first workspace.
- H2: no decrypted token value is ever logged, across insert/update/delete/
  refresh (caplog assertion at DEBUG level).
- M1 fix — reassign A -> B: the DEDICATED removal-only enqueue
  (``remove_user_id``) removes A's event + soft-deletes A's mapping, while
  the normal current-assignee enqueue independently creates B's event +
  mapping. Unassign A -> None: same removal, no new mapping is ever created.
  Force-removal is idempotent on replay and a clean no-op when there was
  never a mapping for the given user in the first place.

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is used
only for random slug suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import datetime
import logging
import uuid
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.config import Settings
from app.integrations.google_calendar import GoogleCalendarTokens
from app.integrations.token_crypto import TokenCrypto
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB connection — same convention as tests/workers/test_recurring_tasks.py
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_SVC_MOD = "app.modules.calendar.service"


@pytest.fixture(autouse=True)
def _ensure_calendar_logger_enabled() -> None:
    """Defensive: full-suite ordering can disable this module's logger.

    m6 fix — mirrors the identical fixture in
    ``tests/workers/test_calendar_sync_inbound.py``. Any earlier test that
    creates a FastAPI ``TestClient(create_app())`` triggers
    ``app/core/events.py::lifespan`` -> ``run_migrations()``, and Alembic's
    ``alembic/env.py`` calls ``logging.config.fileConfig(...)`` with the
    stdlib default ``disable_existing_loggers=True`` — which sets
    ``.disabled = True`` on EVERY logger that already existed at that point
    (including ``app.modules.calendar.service``'s, created at import time)
    for the rest of the process. That would silently swallow every
    ``logger.warning(...)``/``logger.info(...)`` call this module makes,
    making the H2 no-secrets-in-logs assertion below order-dependent on the
    wider suite (and able to pass vacuously against an empty caplog). Force
    it back on before each test so they are not.
    """
    logging.getLogger("app.modules.calendar.service").disabled = False


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Fresh NullPool session — no RLS GUCs set, no bypass."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


# ---------------------------------------------------------------------------
# Settings / crypto fixture
# ---------------------------------------------------------------------------


def _test_settings() -> Settings:
    """A ``google_calendar_enabled``-True Settings with a real Fernet key.

    NOTE: pydantic-settings only honours the env ALIAS as a constructor kwarg
    (mirrors ``tests/unit/modules/calendar/test_service_oauth.py``). The
    default ``.env`` TOKEN_ENCRYPTION_KEY is NOT a valid Fernet key (fails at
    ``Fernet(key)`` construction), so a freshly generated one is required for
    any test that actually decrypts tokens.
    """
    return Settings(
        JWT_SECRET="test-jwt-secret-32chars-minimum!!",
        TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        GOOGLE_OAUTH_CLIENT_ID="test-client-id",
        GOOGLE_OAUTH_CLIENT_SECRET="test-client-secret",
        GOOGLE_CALENDAR_REDIRECT_URI="http://localhost:8000/api/internal/calendar/google/callback",
        FRONTEND_URL="http://localhost:3000",
    )


def _make_mock_client(*, event_id: str = "google-evt-1", etag: str = '"etag-1"') -> MagicMock:
    """A MagicMock standing in for GoogleCalendarClient (async members only)."""
    client = MagicMock()
    client.insert_event = AsyncMock(return_value={"id": event_id, "etag": etag})
    client.update_event = AsyncMock(return_value={"id": event_id, "etag": etag})
    client.delete_event = AsyncMock(return_value=None)
    client.refresh_access_token = AsyncMock()
    return client


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _insert_user(session: AsyncSession, *, label: str) -> uuid.UUID:
    user_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for a random suffix only
    await session.execute(
        text(
            """
            INSERT INTO users
                (id, email, first_name, last_name, full_name, status, created_at, updated_at)
            VALUES (:id, :email, :first_name, :last_name, :name, 'active', now(), now())
            """
        ),
        {
            "id": str(user_id),
            "email": f"{slug}@calendar-sync-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_org_ws(
    session: AsyncSession, *, label: str, owner_user_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            """
            INSERT INTO organizations (id, name, slug, owner_user_id, created_at, updated_at)
            VALUES (:id, :name, :slug, :owner, now(), now())
            """
        ),
        {
            "id": str(org_id),
            "name": f"{label} Org",
            "slug": f"org-{slug}",
            "owner": str(owner_user_id),
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, now(), now())
            """
        ),
        {"id": str(ws_id), "org_id": str(org_id), "name": f"{label} WS", "slug": f"ws-{slug}"},
    )
    return org_id, ws_id


async def _insert_pipeline_with_stages(
    session: AsyncSession, *, org_id: uuid.UUID, ws_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Task pipeline with 2 stages: To Do (0, non-terminal), Done (1, terminal).

    Returns (pipeline_id, todo_stage_id, done_stage_id).
    """
    pipeline_id = uuid.uuid7()
    todo_id = uuid.uuid7()
    done_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO pipelines (id, organization_id, workspace_id, name, kind,
                                   is_default, created_at, updated_at)
            VALUES (:id, :org, :ws, 'Test Calendar Sync Pipeline', 'task', false, now(), now())
            """
        ),
        {"id": str(pipeline_id), "org": str(org_id), "ws": str(ws_id)},
    )
    for stage_id, sname, pos, terminal in (
        (todo_id, "To Do", 0, False),
        (done_id, "Done", 1, True),
    ):
        await session.execute(
            text(
                """
                INSERT INTO pipeline_stages (id, pipeline_id, workspace_id, name,
                                             position, is_default, is_terminal, win,
                                             created_at, updated_at)
                VALUES (:id, :pipeline, :ws, :name, :pos, false, :terminal, false,
                        now(), now())
                """
            ),
            {
                "id": str(stage_id),
                "pipeline": str(pipeline_id),
                "ws": str(ws_id),
                "name": sname,
                "pos": pos,
                "terminal": terminal,
            },
        )
    return pipeline_id, todo_id, done_id


async def _insert_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    owner_user_id: uuid.UUID,
    assignee_user_id: uuid.UUID | None,
    pipeline_id: uuid.UUID,
    stage_id: uuid.UUID,
    name: str,
    description: str | None = None,
    due_at: datetime.datetime | None = None,
    completed_at: datetime.datetime | None = None,
) -> uuid.UUID:
    task_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO tasks (
                id, organization_id, workspace_id, owner_user_id, assignee_user_id,
                pipeline_id, stage_id, name, description, due_at, completed_at,
                created_at, updated_at
            )
            VALUES (
                :id, :org, :ws, :owner, :assignee,
                :pipeline, :stage, :name, :description, :due_at, :completed_at,
                now(), now()
            )
            """
        ),
        {
            "id": str(task_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(owner_user_id),
            "assignee": str(assignee_user_id) if assignee_user_id else None,
            "pipeline": str(pipeline_id),
            "stage": str(stage_id),
            "name": name,
            "description": description,
            "due_at": due_at,
            "completed_at": completed_at,
        },
    )
    return task_id


async def _mark_task_completed(
    session: AsyncSession, task_id: uuid.UUID, *, completed_at: datetime.datetime
) -> None:
    await session.execute(
        text("UPDATE tasks SET completed_at = :c, updated_at = now() WHERE id = :id"),
        {"c": completed_at, "id": str(task_id)},
    )


async def _soft_delete_task(session: AsyncSession, task_id: uuid.UUID) -> None:
    await session.execute(
        text("UPDATE tasks SET deleted_at = now(), updated_at = now() WHERE id = :id"),
        {"id": str(task_id)},
    )


async def _update_task_due_at(
    session: AsyncSession, task_id: uuid.UUID, *, due_at: datetime.datetime
) -> None:
    await session.execute(
        text("UPDATE tasks SET due_at = :d, updated_at = now() WHERE id = :id"),
        {"d": due_at, "id": str(task_id)},
    )


async def _update_task_assignee(
    session: AsyncSession, task_id: uuid.UUID, *, assignee_user_id: uuid.UUID | None
) -> None:
    """M1 fix — simulate the task API's reassign/unassign UPDATE (A -> B or A -> None)."""
    await session.execute(
        text(
            "UPDATE tasks SET assignee_user_id = :a, updated_at = now() WHERE id = :id"
        ),
        {"a": str(assignee_user_id) if assignee_user_id else None, "id": str(task_id)},
    )


async def _insert_connection(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    crypto: TokenCrypto,
    access_token: str | None,
    refresh_token: str | None,
    token_expires_at: datetime.datetime | None,
    scopes: str = "https://www.googleapis.com/auth/calendar.events",
    status: str = "connected",
) -> uuid.UUID:
    conn_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO calendar_connections (
                id, user_id, provider, scopes, access_token_encrypted,
                refresh_token_encrypted, token_expires_at, status,
                created_at, updated_at
            )
            VALUES (
                :id, :user_id, 'google_calendar', :scopes, :access,
                :refresh, :expires, :status,
                now(), now()
            )
            """
        ),
        {
            "id": str(conn_id),
            "user_id": str(user_id),
            "scopes": scopes,
            "access": crypto.encrypt(access_token) if access_token else None,
            "refresh": crypto.encrypt(refresh_token) if refresh_token else None,
            "expires": token_expires_at,
            "status": status,
        },
    )
    return conn_id


async def _fetch_connection(session: AsyncSession, user_id: uuid.UUID):
    result = await session.execute(
        text(
            """
            SELECT user_id, scopes, access_token_encrypted, refresh_token_encrypted,
                   token_expires_at, status
            FROM calendar_connections
            WHERE user_id = :u AND deleted_at IS NULL
            """
        ),
        {"u": str(user_id)},
    )
    return result.one()


async def _fetch_live_mapping(session: AsyncSession, *, task_id: uuid.UUID, user_id: uuid.UUID):
    result = await session.execute(
        text(
            """
            SELECT id, organization_id, workspace_id, user_id, task_id,
                   google_event_id, etag, last_synced_hash, status, deleted_at
            FROM calendar_events_sync
            WHERE task_id = :t AND user_id = :u AND deleted_at IS NULL
            """
        ),
        {"t": str(task_id), "u": str(user_id)},
    )
    return result.one_or_none()


async def _fetch_all_mappings(session: AsyncSession, *, task_id: uuid.UUID):
    result = await session.execute(
        text(
            "SELECT id, user_id, deleted_at FROM calendar_events_sync WHERE task_id = :t"
        ),
        {"t": str(task_id)},
    )
    return result.fetchall()


async def _cleanup(
    session: AsyncSession,
    *,
    ws_ids: list[uuid.UUID],
    pipeline_ids: list[uuid.UUID],
    org_ids: list[uuid.UUID],
    user_ids: list[uuid.UUID],
) -> None:
    for ws_id in ws_ids:
        await session.execute(
            text("DELETE FROM calendar_events_sync WHERE workspace_id = :ws"),
            {"ws": str(ws_id)},
        )
        await session.execute(
            text("DELETE FROM tasks WHERE workspace_id = :ws"), {"ws": str(ws_id)}
        )
    for user_id in user_ids:
        await session.execute(
            text("DELETE FROM calendar_connections WHERE user_id = :u"), {"u": str(user_id)}
        )
    for pipeline_id in pipeline_ids:
        await session.execute(
            text("DELETE FROM pipeline_stages WHERE pipeline_id = :p"), {"p": str(pipeline_id)}
        )
    for pipeline_id in pipeline_ids:
        await session.execute(text("DELETE FROM pipelines WHERE id = :p"), {"p": str(pipeline_id)})
    for ws_id in ws_ids:
        await session.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": str(ws_id)})
    for org_id in org_ids:
        await session.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)})
    for user_id in user_ids:
        await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)})


class _Fixture:
    """One seeded org/workspace/pipeline/owner/assignee, with its own connection."""

    def __init__(self) -> None:
        self.org_id: uuid.UUID
        self.ws_id: uuid.UUID
        self.owner_id: uuid.UUID
        self.assignee_id: uuid.UUID
        self.pipeline_id: uuid.UUID
        self.todo_stage_id: uuid.UUID
        self.done_stage_id: uuid.UUID


@contextlib.asynccontextmanager
async def _seeded_workspace(
    label: str,
    *,
    crypto: TokenCrypto,
    connect_assignee: bool = True,
    access_token: str = "ACCESS-TOKEN",
    refresh_token: str = "REFRESH-TOKEN",
    token_expires_at: datetime.datetime | None = None,
) -> AsyncGenerator[_Fixture]:
    fx = _Fixture()
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        fx.owner_id = await _insert_user(session, label=f"{label}-owner")
        fx.assignee_id = await _insert_user(session, label=f"{label}-assignee")
        fx.org_id, fx.ws_id = await _insert_org_ws(session, label=label, owner_user_id=fx.owner_id)
        fx.pipeline_id, fx.todo_stage_id, fx.done_stage_id = await _insert_pipeline_with_stages(
            session, org_id=fx.org_id, ws_id=fx.ws_id
        )
        if connect_assignee:
            expires = token_expires_at or (_utcnow() + datetime.timedelta(hours=1))
            await _insert_connection(
                session,
                user_id=fx.assignee_id,
                crypto=crypto,
                access_token=access_token,
                refresh_token=refresh_token,
                token_expires_at=expires,
            )
    try:
        yield fx
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                ws_ids=[fx.ws_id],
                pipeline_ids=[fx.pipeline_id],
                org_ids=[fx.org_id],
                user_ids=[fx.owner_id, fx.assignee_id],
            )


# ---------------------------------------------------------------------------
# Create — insert_event + mapping row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_create_task_inserts_event_and_mapping() -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("create", crypto=crypto) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Ship the report",
                description="Wrap up Q3 numbers",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-created")
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )

        assert client.insert_event.await_count == 1
        assert client.update_event.await_count == 0
        access_token_used = client.insert_event.call_args.args[0]
        assert access_token_used == "ACCESS-TOKEN"

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            mapping = await _fetch_live_mapping(session, task_id=task_id, user_id=fx.assignee_id)
        assert mapping is not None
        assert mapping.status == "synced"
        assert mapping.google_event_id == "evt-created"
        assert mapping.organization_id == fx.org_id
        assert mapping.workspace_id == fx.ws_id


# ---------------------------------------------------------------------------
# Advisory lock serializes the check-then-act mapping lookup (review-gate FIX 3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_outbound_sync_acquires_advisory_lock_before_mapping_lookup() -> None:
    """A ``pg_advisory_xact_lock`` keyed on ``(task_id, resolved_assignee)``
    must be acquired BEFORE the ``get_mapping`` check-then-act read that
    guards the ``insert_event`` vs. ``update_event`` branch.

    Without this lock, two concurrent ``sync_task_outbound`` jobs for the
    SAME (task_id, user_id) can both read ``mapping=None`` and both call
    ``client.insert_event``, creating two Google events for one task —
    ``upsert_mapping``'s ON CONFLICT then keeps only one mapping row and
    silently orphans the other Google event forever.

    A deterministic two-worker race is impractical to reproduce against a
    single test-owned connection (the lock only actually blocks a SECOND,
    concurrently open Postgres transaction/connection — not a second call on
    the same session). This test instead proves the ORDERING half of the
    fix via a spy on ``AsyncSession.execute``: the lock statement must be
    issued, and it must be issued strictly before the ``calendar_events_sync``
    mapping SELECT in the very same sync call.
    """
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("advisory-lock", crypto=crypto) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Advisory-lock coverage",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-advisory-lock")

        executed_sql: list[str] = []
        original_execute = AsyncSession.execute

        async def _spy_execute(
            self: AsyncSession, statement: Any, *args: Any, **kwargs: Any
        ) -> Any:
            executed_sql.append(str(statement))
            return await original_execute(self, statement, *args, **kwargs)

        with (
            patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client),
            patch.object(AsyncSession, "execute", _spy_execute),
        ):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )

        lock_idx = next(
            (i for i, sql in enumerate(executed_sql) if "pg_advisory_xact_lock" in sql), None
        )
        mapping_idx = next(
            (i for i, sql in enumerate(executed_sql) if "calendar_events_sync" in sql), None
        )
        assert lock_idx is not None, "the advisory lock statement must be executed"
        assert mapping_idx is not None, "the calendar_events_sync mapping lookup must run"
        assert lock_idx < mapping_idx, (
            "the advisory lock must be acquired BEFORE the check-then-act "
            "calendar_events_sync mapping lookup it is meant to serialize"
        )

        # The lock must not have changed observable behavior for the normal
        # single-caller path — still exactly one insert_event.
        assert client.insert_event.await_count == 1


# ---------------------------------------------------------------------------
# Update — update_event on the SAME google_event_id, no new mapping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_update_task_calls_update_event_same_id_no_new_mapping() -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("update", crypto=crypto) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Draft the memo",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-stable")
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )
        assert client.insert_event.await_count == 1

        new_due = due + datetime.timedelta(hours=3)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _update_task_due_at(session, task_id, due_at=new_due)

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )

        assert client.insert_event.await_count == 1, "no second insert"
        assert client.update_event.await_count == 1
        update_call = client.update_event.call_args
        assert update_call.args[2] == "evt-stable", "must target the SAME google event id"

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            rows = await _fetch_all_mappings(session, task_id=task_id)
        assert len(rows) == 1, "update must never create a second mapping row"


# ---------------------------------------------------------------------------
# Complete — delete_event + soft-deleted mapping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_complete_task_removes_event_and_soft_deletes_mapping() -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("complete", crypto=crypto) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Finish onboarding doc",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-to-remove")
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _mark_task_completed(session, task_id, completed_at=_utcnow())

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )

        assert client.delete_event.await_count == 1
        delete_call = client.delete_event.call_args
        assert delete_call.args[2] == "evt-to-remove"

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            live = await _fetch_live_mapping(session, task_id=task_id, user_id=fx.assignee_id)
            rows = await _fetch_all_mappings(session, task_id=task_id)
        assert live is None, "the mapping must no longer be LIVE"
        assert len(rows) == 1, "soft-delete only — never a hard delete"
        assert rows[0].deleted_at is not None


# ---------------------------------------------------------------------------
# Delete — soft-deleted task, assignee supplied as caller-side fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_deleted_task_removes_event_and_soft_deletes_mapping() -> None:
    """Mirrors the task API's delete route: TaskService.get() 404s on a
    soft-deleted task, so the ROUTE captures ``assignee_user_id`` BEFORE the
    delete and threads it through as the worker's fallback parameter — this
    test exercises exactly that fallback path.
    """
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("delete", crypto=crypto) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Task to be deleted",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-deleted-task")
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _soft_delete_task(session, task_id)

        # The route captured assignee_user_id BEFORE the soft-delete — this
        # is the ONLY way the worker can still resolve who to clean up for,
        # since TaskService.get() now 404s on this task_id.
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                assignee_user_id=str(fx.assignee_id),
                settings=settings,
            )

        assert client.delete_event.await_count == 1
        assert client.delete_event.call_args.args[2] == "evt-deleted-task"

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            live = await _fetch_live_mapping(session, task_id=task_id, user_id=fx.assignee_id)
            rows = await _fetch_all_mappings(session, task_id=task_id)
        assert live is None
        assert len(rows) == 1
        assert rows[0].deleted_at is not None


# ---------------------------------------------------------------------------
# Replay idempotency — no duplicate mapping, no redundant Google write
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_replay_with_unchanged_state_is_idempotent() -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("replay", crypto=crypto) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Idempotent sync target",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-replay")
        kwargs = dict(
            task_id=str(task_id),
            workspace_id=str(fx.ws_id),
            organization_id=str(fx.org_id),
            settings=settings,
        )
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(**kwargs)
            await _sync_task_outbound_async(**kwargs)  # exact replay — nothing changed

        assert client.insert_event.await_count == 1, "must not insert twice"
        assert client.update_event.await_count == 0, (
            "unchanged-hash short-circuit must skip the redundant update_event call"
        )

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            rows = await _fetch_all_mappings(session, task_id=task_id)
        assert len(rows) == 1, "replay must create ZERO extra mapping rows"


# ---------------------------------------------------------------------------
# No connection — no Google call, no mapping (no-op)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_assignee_without_connection_is_a_noop() -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("no-conn", crypto=crypto, connect_assignee=False) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="No calendar connected",
                due_at=due,
            )

        client = _make_mock_client()
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )

        assert client.insert_event.await_count == 0
        assert client.update_event.await_count == 0
        assert client.delete_event.await_count == 0

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            live = await _fetch_live_mapping(session, task_id=task_id, user_id=fx.assignee_id)
        assert live is None


# ---------------------------------------------------------------------------
# Expired token — refresh_access_token called before the event op
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_expired_token_triggers_refresh_before_event_op() -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)
    expired_at = _utcnow() - datetime.timedelta(minutes=5)

    async with _seeded_workspace(
        "expired",
        crypto=crypto,
        access_token="OLD-ACCESS",
        refresh_token="OLD-REFRESH",
        token_expires_at=expired_at,
    ) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Needs a fresh token",
                due_at=due,
            )

        new_expiry = _utcnow() + datetime.timedelta(hours=1)
        client = _make_mock_client(event_id="evt-refreshed")
        client.refresh_access_token = AsyncMock(
            return_value=GoogleCalendarTokens(
                access_token="NEW-ACCESS",
                refresh_token="NEW-REFRESH",
                expires_at=new_expiry,
                scope="https://www.googleapis.com/auth/calendar.events",
            )
        )

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )

        assert client.refresh_access_token.await_count == 1
        assert client.refresh_access_token.call_args.args[0] == "OLD-REFRESH"
        assert client.insert_event.await_count == 1
        assert client.insert_event.call_args.args[0] == "NEW-ACCESS", (
            "the event op must use the FRESHLY refreshed access token"
        )

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row = await _fetch_connection(session, fx.assignee_id)

        assert crypto.decrypt(row.access_token_encrypted) == "NEW-ACCESS"
        assert crypto.decrypt(row.refresh_token_encrypted) == "NEW-REFRESH"
        assert row.token_expires_at is not None
        # Unrelated columns must be passed through UNCHANGED by the refresh
        # (upsert_connection's ON CONFLICT clobbers anything not supplied).
        assert row.scopes == "https://www.googleapis.com/auth/calendar.events"
        assert row.status == "connected"


# ---------------------------------------------------------------------------
# R4 isolation — explicit user_id/workspace_id filters under RLS bypass
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_cross_workspace_and_cross_user_isolation() -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace(
        "r4-a", crypto=crypto, access_token="ACCESS-A", refresh_token="REFRESH-A"
    ) as fx_a, _seeded_workspace(
        "r4-b", crypto=crypto, access_token="ACCESS-B", refresh_token="REFRESH-B"
    ) as fx_b:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_a = await _insert_task(
                session,
                org_id=fx_a.org_id,
                ws_id=fx_a.ws_id,
                owner_user_id=fx_a.owner_id,
                assignee_user_id=fx_a.assignee_id,
                pipeline_id=fx_a.pipeline_id,
                stage_id=fx_a.todo_stage_id,
                name="Workspace A task",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-ws-a")
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_a),
                workspace_id=str(fx_a.ws_id),
                organization_id=str(fx_a.org_id),
                settings=settings,
            )

        # Only workspace A's assignee's token was ever used.
        assert client.insert_event.call_args.args[0] == "ACCESS-A"

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            mapping_a = await _fetch_live_mapping(session, task_id=task_a, user_id=fx_a.assignee_id)
            # Explicit workspace_id filter: workspace B must see NOTHING from
            # workspace A's sync — no leakage across the RLS-bypass boundary.
            leaked = await session.execute(
                text(
                    "SELECT COUNT(*) FROM calendar_events_sync WHERE workspace_id = :ws"
                ),
                {"ws": str(fx_b.ws_id)},
            )
            leaked_count = leaked.scalar_one()
            # Explicit user_id filter: workspace B's assignee's connection
            # must remain wholly untouched (still A/B's own distinct tokens).
            conn_b = await _fetch_connection(session, fx_b.assignee_id)

        assert mapping_a is not None
        assert mapping_a.workspace_id == fx_a.ws_id
        assert leaked_count == 0
        assert crypto.decrypt(conn_b.access_token_encrypted) == "ACCESS-B"


# ---------------------------------------------------------------------------
# H2 — no decrypted token value is ever logged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_h2_no_secrets_in_logs_across_all_operations(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)
    secret_access = "SECRET-ACCESS-do-not-log-9f8e7d"
    secret_refresh = "SECRET-REFRESH-do-not-log-1a2b3c"
    secret_new_access = "SECRET-NEW-ACCESS-do-not-log-5x6y7z"
    secret_new_refresh = "SECRET-NEW-REFRESH-do-not-log-4d5e6f"
    expired_at = _utcnow() - datetime.timedelta(minutes=5)

    async with _seeded_workspace(
        "h2",
        crypto=crypto,
        access_token=secret_access,
        refresh_token=secret_refresh,
        token_expires_at=expired_at,  # force a refresh on the very first sync
    ) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="H2 log-safety target",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-h2")
        client.refresh_access_token = AsyncMock(
            return_value=GoogleCalendarTokens(
                access_token=secret_new_access,
                refresh_token=secret_new_refresh,
                expires_at=_utcnow() + datetime.timedelta(hours=1),
                scope="https://www.googleapis.com/auth/calendar.events",
            )
        )

        kwargs = dict(
            task_id=str(task_id),
            workspace_id=str(fx.ws_id),
            organization_id=str(fx.org_id),
            settings=settings,
        )

        with caplog.at_level(logging.DEBUG):
            with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
                # 1) create -> triggers a refresh (expired), then insert_event.
                await _sync_task_outbound_async(**kwargs)

            async with _new_session() as session, session.begin():
                await _set_bypass(session)
                await _update_task_due_at(
                    session, task_id, due_at=due + datetime.timedelta(hours=2)
                )

            with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
                # 2) update -> update_event.
                await _sync_task_outbound_async(**kwargs)

            async with _new_session() as session, session.begin():
                await _set_bypass(session)
                await _mark_task_completed(session, task_id, completed_at=_utcnow())

            with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
                # 3) complete -> delete_event.
                await _sync_task_outbound_async(**kwargs)

        secrets = [secret_access, secret_refresh, secret_new_access, secret_new_refresh]
        for record in caplog.records:
            message = record.getMessage()
            for secret in secrets:
                assert secret not in message, f"secret leaked into logs: {secret!r}"


# ---------------------------------------------------------------------------
# M1 fix — reassign/unassign orphans the OLD assignee's event + mapping
# ---------------------------------------------------------------------------
#
# ``remove_user_id`` is a SEPARATE, dedicated removal-only enqueue (see
# CalendarService.sync_outbound's remove_user_id branch /
# remove_outbound_for_user) that the task API's update route issues IN
# ADDITION TO the normal current-assignee enqueue whenever the assignee
# actually changes. These tests exercise both enqueues directly via
# ``_sync_task_outbound_async``, mirroring how the two routes' separate
# ``enqueue_task_sync(...)`` calls land as two independent worker runs.


@pytest.mark.asyncio
@pytest.mark.integration
async def test_reassign_removes_old_assignee_event_and_creates_new_for_new_assignee() -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("reassign", crypto=crypto) as fx:
        # fx.assignee_id is assignee A, already connected by the fixture.
        due = _utcnow() + datetime.timedelta(days=1)
        b_id: uuid.UUID | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Reassign target",
                due_at=due,
            )
            b_id = await _insert_user(session, label="reassign-b")
            await _insert_connection(
                session,
                user_id=b_id,
                crypto=crypto,
                access_token="ACCESS-B",
                refresh_token="REFRESH-B",
                token_expires_at=_utcnow() + datetime.timedelta(hours=1),
            )

        try:
            # A's event is created first (normal sync while A is assignee).
            client_a = _make_mock_client(event_id="evt-a")
            with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client_a):
                await _sync_task_outbound_async(
                    task_id=str(task_id),
                    workspace_id=str(fx.ws_id),
                    organization_id=str(fx.org_id),
                    settings=settings,
                )
            assert client_a.insert_event.await_count == 1

            # Reassign A -> B (mirrors the task API's UPDATE route committing
            # the new assignee_user_id).
            async with _new_session() as session, session.begin():
                await _set_bypass(session)
                await _update_task_assignee(session, task_id, assignee_user_id=b_id)

            client_b = _make_mock_client(event_id="evt-b")
            with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client_b):
                # The NORMAL current-assignee enqueue -> creates B's event.
                await _sync_task_outbound_async(
                    task_id=str(task_id),
                    workspace_id=str(fx.ws_id),
                    organization_id=str(fx.org_id),
                    settings=settings,
                )
                # The DEDICATED removal-only enqueue -> force-removes A's event.
                await _sync_task_outbound_async(
                    task_id=str(task_id),
                    workspace_id=str(fx.ws_id),
                    organization_id=str(fx.org_id),
                    remove_user_id=str(fx.assignee_id),
                    settings=settings,
                )

            assert client_b.insert_event.await_count == 1
            assert client_b.delete_event.await_count == 1
            delete_call = client_b.delete_event.call_args
            assert delete_call.args[2] == "evt-a", "must delete A's OWN google event"

            async with _new_session() as session, session.begin():
                await _set_bypass(session)
                mapping_a = await _fetch_live_mapping(
                    session, task_id=task_id, user_id=fx.assignee_id
                )
                mapping_b = await _fetch_live_mapping(session, task_id=task_id, user_id=b_id)
                rows_a = await session.execute(
                    text(
                        "SELECT deleted_at FROM calendar_events_sync "
                        "WHERE task_id = :t AND user_id = :u"
                    ),
                    {"t": str(task_id), "u": str(fx.assignee_id)},
                )
                a_row = rows_a.one()

            assert mapping_a is None, "A's mapping must no longer be LIVE"
            assert a_row.deleted_at is not None, "soft-delete only — never a hard delete"
            assert mapping_b is not None
            assert mapping_b.google_event_id == "evt-b"
        finally:
            if b_id is not None:
                async with _new_session() as session, session.begin():
                    await _set_bypass(session)
                    await session.execute(
                        text("DELETE FROM calendar_connections WHERE user_id = :u"),
                        {"u": str(b_id)},
                    )
                    await session.execute(
                        text("DELETE FROM users WHERE id = :u"), {"u": str(b_id)}
                    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_unassign_removes_old_assignee_event_and_creates_no_new_mapping() -> None:
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("unassign", crypto=crypto) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Unassign target",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-unassign")
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )
        assert client.insert_event.await_count == 1

        # Unassign: assignee_user_id -> NULL (mirrors the task API's UPDATE
        # route committing assignee_user_id=None).
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _update_task_assignee(session, task_id, assignee_user_id=None)

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            # The NORMAL current-assignee enqueue -> resolved_assignee is now
            # None -> no-op (fork 6), no new mapping is ever created.
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )
            # The DEDICATED removal-only enqueue -> force-removes A's event.
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                remove_user_id=str(fx.assignee_id),
                settings=settings,
            )

        assert client.insert_event.await_count == 1, "no new mapping is ever created"
        assert client.delete_event.await_count == 1
        assert client.delete_event.call_args.args[2] == "evt-unassign"

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            live = await _fetch_live_mapping(session, task_id=task_id, user_id=fx.assignee_id)
            rows = await _fetch_all_mappings(session, task_id=task_id)
        assert live is None
        assert len(rows) == 1, "soft-delete only — never a hard delete, never a duplicate row"
        assert rows[0].deleted_at is not None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_force_removal_is_idempotent_on_replay() -> None:
    """A replayed removal-only enqueue (e.g. a retried/duplicated Celery
    delivery) must not call ``delete_event`` a second time nor touch the
    mapping again once it is already soft-deleted."""
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("force-remove-replay", crypto=crypto) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=fx.assignee_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Idempotent force-remove target",
                due_at=due,
            )

        client = _make_mock_client(event_id="evt-force-remove")
        kwargs = dict(
            task_id=str(task_id),
            workspace_id=str(fx.ws_id),
            organization_id=str(fx.org_id),
            remove_user_id=str(fx.assignee_id),
            settings=settings,
        )
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                settings=settings,
            )  # normal sync first -> creates the mapping to be removed
            await _sync_task_outbound_async(**kwargs)  # force-remove
            await _sync_task_outbound_async(**kwargs)  # REPLAY — must be a no-op

        assert client.delete_event.await_count == 1, "replay must not call delete_event again"

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            rows = await _fetch_all_mappings(session, task_id=task_id)
        assert len(rows) == 1, "replay must never create a second mapping row"
        assert rows[0].deleted_at is not None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_force_removal_with_no_mapping_is_a_noop() -> None:
    """A removal-only enqueue for a user who was never actually mapped to
    this task must be a clean no-op — no Google call, nothing to soft-delete."""
    from app.workers.tasks.calendar_sync import _sync_task_outbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("force-remove-noop", crypto=crypto) as fx:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.owner_id,
                assignee_user_id=None,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Never assigned to fx.assignee_id",
                due_at=due,
            )

        client = _make_mock_client()
        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _sync_task_outbound_async(
                task_id=str(task_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
                remove_user_id=str(fx.assignee_id),
                settings=settings,
            )

        assert client.delete_event.await_count == 0
        assert client.insert_event.await_count == 0

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            rows = await _fetch_all_mappings(session, task_id=task_id)
        assert rows == []
