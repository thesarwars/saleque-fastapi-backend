"""Tests for the inbound Google Calendar sync worker (EPIC-19 / STORY-072, T10).

All DB-touching tests connect to the real Postgres instance (mirrors
``tests/workers/test_calendar_sync_outbound.py``) — the auto-disconnect /
most-recent-wins / idempotency guarantees hinge on the real partial UNIQUE
indexes and the FORCE ROW LEVEL SECURITY policies on ``calendar_connections``
/ ``calendar_events_sync`` / ``tasks`` (migrations 029/030, R1/R2), which
cannot be faithfully proven with a fully-mocked session. The Google Calendar
HTTP client is fully mocked (via monkeypatching
``app.modules.calendar.service.get_google_calendar_client``) — no network.

Covers
------
- Google-side deletion (``status: "cancelled"``) -> mapped task
  ``completed_at`` set when ``google_calendar_inbound_delete_completes_task``
  is True (default); mapping soft-deleted either way.
- Same deletion with the flag OFF -> task left alone, mapping still retired.
- Persistent 401 (revocation, even after an explicit forced-refresh retry)
  -> connection auto-disconnected (status='disconnected', tokens NULL) + a
  ``calendar.disconnected`` notification created; idempotent (no
  double-notify), both structurally (excluded from the next sweep) and via
  the internal guard.
- Concurrent edit (both sides changed since the mapping's last sync point)
  -> most-recent-wins applied in BOTH directions (Google wins / task wins)
  AND a conflict log line is emitted either way.
- 410 syncToken expired -> transparent full-resync retry (``sync_token=None``).
- A successful poll persists the new ``sync_token`` on the connection.
- Beat wiring: ``celery_app.conf.beat_schedule`` carries the inbound entry.
- H2: no decrypted token value is ever logged, across poll / natural refresh
  / forced-refresh / 401-disconnect (caplog assertion at DEBUG level).
- R4 isolation: two independent connections are swept in ONE poll_inbound()
  call; each only ever touches its OWN workspace/task/mapping.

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
from app.integrations.google_calendar import (
    GoogleCalendarAuthError,
    GoogleCalendarSyncTokenExpiredError,
)
from app.integrations.token_crypto import TokenCrypto
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB connection — same convention as tests/workers/test_calendar_sync_outbound.py
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_SVC_MOD = "app.modules.calendar.service"


@pytest.fixture(autouse=True)
def _ensure_calendar_logger_enabled() -> None:
    """Defensive: full-suite ordering can disable this module's logger.

    Any earlier test that creates a FastAPI ``TestClient(create_app())``
    triggers ``app/core/events.py::lifespan`` -> ``run_migrations()``, and
    Alembic's ``alembic/env.py`` calls ``logging.config.fileConfig(...)``
    with the stdlib default ``disable_existing_loggers=True`` — which sets
    ``.disabled = True`` on EVERY logger that already existed at that point
    (including ``app.modules.calendar.service``'s, created at import time)
    for the rest of the process. That silently swallows every
    ``logger.warning(...)`` call in ``poll_inbound()`` regardless of
    ``caplog``'s own level, making the conflict-logging assertions below
    order-dependent on the wider suite. Force it back on before each test so
    they are not.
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


def _iso(value: datetime.datetime) -> str:
    return value.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Settings / crypto fixture
# ---------------------------------------------------------------------------


def _test_settings(*, delete_completes_task: bool = True) -> Settings:
    """A ``google_calendar_enabled``-True Settings with a real Fernet key.

    NOTE: pydantic-settings only honours the env ALIAS as a constructor kwarg
    (mirrors ``test_calendar_sync_outbound.py``). The default ``.env``
    TOKEN_ENCRYPTION_KEY is NOT a valid Fernet key, so a freshly generated
    one is required for any test that actually decrypts tokens.
    """
    return Settings(
        JWT_SECRET="test-jwt-secret-32chars-minimum!!",
        TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        GOOGLE_OAUTH_CLIENT_ID="test-client-id",
        GOOGLE_OAUTH_CLIENT_SECRET="test-client-secret",
        GOOGLE_CALENDAR_REDIRECT_URI="http://localhost:8000/api/internal/calendar/google/callback",
        FRONTEND_URL="http://localhost:3000",
        GOOGLE_CALENDAR_INBOUND_DELETE_COMPLETES_TASK=delete_completes_task,
    )


def _make_mock_client(
    *,
    list_changes: AsyncMock | None = None,
    refresh_access_token: AsyncMock | None = None,
) -> MagicMock:
    """A MagicMock standing in for GoogleCalendarClient (async members only)."""
    client = MagicMock()
    client.list_changes = list_changes or AsyncMock(return_value=([], None))
    client.refresh_access_token = refresh_access_token or AsyncMock()
    return client


def _google_event(
    *,
    event_id: str,
    status: str = "confirmed",
    updated: datetime.datetime,
    due_at: datetime.datetime | None = None,
    etag: str = '"etag-default"',
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "id": event_id,
        "status": status,
        "etag": etag,
        "updated": _iso(updated),
    }
    if due_at is not None:
        event["start"] = {"dateTime": _iso(due_at)}
        event["end"] = {"dateTime": _iso(due_at + datetime.timedelta(minutes=30))}
    return event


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
            "email": f"{slug}@calendar-sync-inbound-test.example.com",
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
    """Task pipeline with 2 stages: To Do (0, non-terminal), Done (1, terminal)."""
    pipeline_id = uuid.uuid7()
    todo_id = uuid.uuid7()
    done_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO pipelines (id, organization_id, workspace_id, name, kind,
                                   is_default, created_at, updated_at)
            VALUES (:id, :org, :ws, 'Test Inbound Sync Pipeline', 'task', false, now(), now())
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
    assignee_user_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    stage_id: uuid.UUID,
    name: str,
    due_at: datetime.datetime,
    updated_at: datetime.datetime | None = None,
    recurring_rule: str | None = None,
    recurrence_enabled: bool = True,
    recurrence_spawn_on: str = "completed_at",
) -> uuid.UUID:
    task_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO tasks (
                id, organization_id, workspace_id, owner_user_id, assignee_user_id,
                pipeline_id, stage_id, name, due_at,
                recurring_rule, recurrence_enabled, recurrence_spawn_on,
                created_at, updated_at
            )
            VALUES (
                :id, :org, :ws, :owner, :assignee,
                :pipeline, :stage, :name, :due_at,
                :recurring_rule, :recurrence_enabled, :recurrence_spawn_on,
                now(), COALESCE(:updated_at, now())
            )
            """
        ),
        {
            "id": str(task_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(owner_user_id),
            "assignee": str(assignee_user_id),
            "pipeline": str(pipeline_id),
            "stage": str(stage_id),
            "name": name,
            "due_at": due_at,
            "updated_at": updated_at,
            "recurring_rule": recurring_rule,
            "recurrence_enabled": recurrence_enabled,
            "recurrence_spawn_on": recurrence_spawn_on,
        },
    )
    return task_id


async def _insert_connection(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    crypto: TokenCrypto,
    access_token: str | None,
    refresh_token: str | None,
    token_expires_at: datetime.datetime | None,
    sync_token: str | None = None,
    status: str = "connected",
) -> uuid.UUID:
    conn_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO calendar_connections (
                id, user_id, provider, scopes, access_token_encrypted,
                refresh_token_encrypted, token_expires_at, sync_token, status,
                created_at, updated_at
            )
            VALUES (
                :id, :user_id, 'google_calendar',
                'https://www.googleapis.com/auth/calendar.events', :access,
                :refresh, :expires, :sync_token, :status,
                now(), now()
            )
            """
        ),
        {
            "id": str(conn_id),
            "user_id": str(user_id),
            "access": crypto.encrypt(access_token) if access_token else None,
            "refresh": crypto.encrypt(refresh_token) if refresh_token else None,
            "expires": token_expires_at,
            "sync_token": sync_token,
            "status": status,
        },
    )
    return conn_id


async def _insert_mapping(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    task_id: uuid.UUID,
    google_event_id: str,
    etag: str | None = None,
    status: str = "synced",
    updated_at: datetime.datetime | None = None,
) -> uuid.UUID:
    mapping_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO calendar_events_sync (
                id, organization_id, workspace_id, user_id, task_id,
                google_event_id, etag, status,
                created_at, updated_at
            )
            VALUES (
                :id, :org, :ws, :user, :task,
                :google_event_id, :etag, :status,
                now(), COALESCE(:updated_at, now())
            )
            """
        ),
        {
            "id": str(mapping_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "user": str(user_id),
            "task": str(task_id),
            "google_event_id": google_event_id,
            "etag": etag,
            "status": status,
            "updated_at": updated_at,
        },
    )
    return mapping_id


async def _fetch_task(session: AsyncSession, task_id: uuid.UUID):
    result = await session.execute(
        text(
            "SELECT id, due_at, completed_at, updated_at, stage_id FROM tasks WHERE id = :id"
        ),
        {"id": str(task_id)},
    )
    return result.one()


async def _fetch_connection(session: AsyncSession, user_id: uuid.UUID):
    result = await session.execute(
        text(
            """
            SELECT user_id, access_token_encrypted, refresh_token_encrypted,
                   sync_token, status, last_error, last_synced_at
            FROM calendar_connections
            WHERE user_id = :u
            """
        ),
        {"u": str(user_id)},
    )
    return result.one()


async def _fetch_live_mapping(session: AsyncSession, *, task_id: uuid.UUID, user_id: uuid.UUID):
    result = await session.execute(
        text(
            """
            SELECT id, google_event_id, etag, status, updated_at, deleted_at
            FROM calendar_events_sync
            WHERE task_id = :t AND user_id = :u AND deleted_at IS NULL
            """
        ),
        {"t": str(task_id), "u": str(user_id)},
    )
    return result.one_or_none()


async def _fetch_all_mappings(session: AsyncSession, *, task_id: uuid.UUID):
    result = await session.execute(
        text("SELECT id, deleted_at FROM calendar_events_sync WHERE task_id = :t"),
        {"t": str(task_id)},
    )
    return result.fetchall()


async def _fetch_notifications(session: AsyncSession, *, user_id: uuid.UUID):
    result = await session.execute(
        text(
            """
            SELECT id, workspace_id, user_id, event_kind, deep_link, dedup_key
            FROM notifications
            WHERE user_id = :u AND event_kind = 'calendar.disconnected'
            """
        ),
        {"u": str(user_id)},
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
    for user_id in user_ids:
        await session.execute(
            text("DELETE FROM notifications WHERE user_id = :u"), {"u": str(user_id)}
        )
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
        self.connection_id: uuid.UUID


@contextlib.asynccontextmanager
async def _seeded_workspace(
    label: str,
    *,
    crypto: TokenCrypto,
    access_token: str = "ACCESS-TOKEN",
    refresh_token: str | None = "REFRESH-TOKEN",
    token_expires_at: datetime.datetime | None = None,
    sync_token: str | None = None,
    connection_status: str = "connected",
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
        expires = token_expires_at or (_utcnow() + datetime.timedelta(hours=1))
        fx.connection_id = await _insert_connection(
            session,
            user_id=fx.assignee_id,
            crypto=crypto,
            access_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=expires,
            sync_token=sync_token,
            status=connection_status,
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
# Deletion -> task completed (flag ON, default)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_google_deletion_completes_mapped_task_when_flag_enabled() -> None:
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings(delete_completes_task=True)
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("del-on", crypto=crypto) as fx:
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
                name="Deleted on Google",
                due_at=due,
            )
            await _insert_mapping(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                user_id=fx.assignee_id,
                task_id=task_id,
                google_event_id="evt-deleted-1",
            )

        event = _google_event(event_id="evt-deleted-1", status="cancelled", updated=_utcnow())
        list_changes = AsyncMock(return_value=([event], "SYNC-TOKEN-DEL"))
        client = _make_mock_client(list_changes=list_changes)

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _poll_calendar_inbound_async(settings=settings)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_row = await _fetch_task(session, task_id)
            live = await _fetch_live_mapping(session, task_id=task_id, user_id=fx.assignee_id)
            rows = await _fetch_all_mappings(session, task_id=task_id)
            conn_row = await _fetch_connection(session, fx.assignee_id)

        assert task_row.completed_at is not None
        assert task_row.stage_id == fx.done_stage_id
        assert live is None, "mapping must no longer be LIVE"
        assert len(rows) == 1 and rows[0].deleted_at is not None, "soft-delete only"
        assert conn_row.sync_token == "SYNC-TOKEN-DEL"


# ---------------------------------------------------------------------------
# Deletion -> task left alone (flag OFF), mapping still retired
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_google_deletion_leaves_task_open_when_flag_disabled() -> None:
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings(delete_completes_task=False)
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("del-off", crypto=crypto) as fx:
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
                name="Deleted on Google, flag off",
                due_at=due,
            )
            await _insert_mapping(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                user_id=fx.assignee_id,
                task_id=task_id,
                google_event_id="evt-deleted-2",
            )

        event = _google_event(event_id="evt-deleted-2", status="cancelled", updated=_utcnow())
        client = _make_mock_client(list_changes=AsyncMock(return_value=([event], "TOK")))

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _poll_calendar_inbound_async(settings=settings)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_row = await _fetch_task(session, task_id)
            live = await _fetch_live_mapping(session, task_id=task_id, user_id=fx.assignee_id)

        assert task_row.completed_at is None, "flag OFF -> task must be left alone"
        assert live is None, "mapping is still retired regardless of the flag"


# ---------------------------------------------------------------------------
# Deletion of a recurring task -> spawn_next_occurrence enqueued (review-gate FIX 2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_google_deletion_of_recurring_task_enqueues_spawn_next_occurrence() -> None:
    """Completing a recurring ``completed_at``-anchored task via an inbound
    Google Calendar deletion must ALSO enqueue ``spawn_next_occurrence`` —
    ``TaskService.complete()`` (the service-layer call ``poll_inbound`` uses)
    does not itself enqueue the spawn worker, unlike the task API's
    ``complete_task`` route (review-gate FIX 2).
    """
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings(delete_completes_task=True)
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("del-spawn", crypto=crypto) as fx:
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
                name="Recurring, deleted on Google",
                due_at=due,
                recurring_rule="FREQ=DAILY",
                recurrence_enabled=True,
                recurrence_spawn_on="completed_at",
            )
            await _insert_mapping(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                user_id=fx.assignee_id,
                task_id=task_id,
                google_event_id="evt-deleted-recurring",
            )

        event = _google_event(
            event_id="evt-deleted-recurring", status="cancelled", updated=_utcnow()
        )
        client = _make_mock_client(list_changes=AsyncMock(return_value=([event], "TOK-SPAWN")))

        with (
            patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client),
            patch(
                "app.workers.tasks.recurring_tasks.enqueue_spawn_next_occurrence"
            ) as mock_spawn,
        ):
            await _poll_calendar_inbound_async(settings=settings)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_row = await _fetch_task(session, task_id)

        assert task_row.completed_at is not None, "task must still be completed"
        mock_spawn.assert_called_once_with(task_id, fx.ws_id, fx.org_id)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_google_deletion_of_non_recurring_task_does_not_enqueue_spawn() -> None:
    """A plain (non-recurring) task completed via inbound deletion must NOT
    enqueue ``spawn_next_occurrence`` — there is no series to continue."""
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings(delete_completes_task=True)
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("del-spawn-none", crypto=crypto) as fx:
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
                name="Non-recurring, deleted on Google",
                due_at=due,
            )
            await _insert_mapping(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                user_id=fx.assignee_id,
                task_id=task_id,
                google_event_id="evt-deleted-non-recurring",
            )

        event = _google_event(
            event_id="evt-deleted-non-recurring", status="cancelled", updated=_utcnow()
        )
        client = _make_mock_client(list_changes=AsyncMock(return_value=([event], "TOK-NONE")))

        with (
            patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client),
            patch(
                "app.workers.tasks.recurring_tasks.enqueue_spawn_next_occurrence"
            ) as mock_spawn,
        ):
            await _poll_calendar_inbound_async(settings=settings)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_row = await _fetch_task(session, task_id)

        assert task_row.completed_at is not None, "task must still be completed"
        mock_spawn.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_google_deletion_of_recurrence_disabled_task_does_not_enqueue_spawn() -> None:
    """A recurring task with ``recurrence_enabled=False`` completed via
    inbound deletion must NOT enqueue ``spawn_next_occurrence`` — the
    off-switch applies here exactly as it does for the API's own
    ``complete_task`` gate."""
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings(delete_completes_task=True)
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("del-spawn-disabled", crypto=crypto) as fx:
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
                name="Recurrence disabled, deleted on Google",
                due_at=due,
                recurring_rule="FREQ=DAILY",
                recurrence_enabled=False,
                recurrence_spawn_on="completed_at",
            )
            await _insert_mapping(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                user_id=fx.assignee_id,
                task_id=task_id,
                google_event_id="evt-deleted-disabled",
            )

        event = _google_event(
            event_id="evt-deleted-disabled", status="cancelled", updated=_utcnow()
        )
        client = _make_mock_client(list_changes=AsyncMock(return_value=([event], "TOK-OFF")))

        with (
            patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client),
            patch(
                "app.workers.tasks.recurring_tasks.enqueue_spawn_next_occurrence"
            ) as mock_spawn,
        ):
            await _poll_calendar_inbound_async(settings=settings)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_row = await _fetch_task(session, task_id)

        assert task_row.completed_at is not None, "task must still be completed"
        mock_spawn.assert_not_called()


# ---------------------------------------------------------------------------
# Persistent 401 -> auto-disconnect + notify
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_persistent_401_after_forced_refresh_disconnects_and_notifies() -> None:
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("revoked", crypto=crypto) as fx:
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
                name="Needs a workspace to notify into",
                due_at=due,
            )
            # A mapping is required for _notify_calendar_disconnected to
            # resolve a workspace_id (calendar_connections carries none).
            await _insert_mapping(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                user_id=fx.assignee_id,
                task_id=task_id,
                google_event_id="evt-any",
            )

        client = _make_mock_client(
            list_changes=AsyncMock(side_effect=GoogleCalendarAuthError("401 on list_changes")),
            refresh_access_token=AsyncMock(
                side_effect=GoogleCalendarAuthError("401 on refresh — revoked")
            ),
        )

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _poll_calendar_inbound_async(settings=settings)

        assert client.list_changes.await_count == 1
        assert client.refresh_access_token.await_count == 1, (
            "the forced refresh retry must be attempted exactly once before disconnecting"
        )

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            conn_row = await _fetch_connection(session, fx.assignee_id)
            notifs = await _fetch_notifications(session, user_id=fx.assignee_id)

        assert conn_row.status == "disconnected"
        assert conn_row.access_token_encrypted is None
        assert conn_row.refresh_token_encrypted is None
        assert len(notifs) == 1
        assert notifs[0].workspace_id == fx.ws_id
        assert notifs[0].deep_link == "/settings/profile"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_persistent_401_disconnect_is_idempotent_no_double_notify() -> None:
    from app.modules.calendar.repository import CalendarConnectionRepository
    from app.modules.calendar.service import CalendarService
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("revoked-idem", crypto=crypto) as fx:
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
                name="Idempotent disconnect target",
                due_at=due,
            )
            await _insert_mapping(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                user_id=fx.assignee_id,
                task_id=task_id,
                google_event_id="evt-any",
            )

        client = _make_mock_client(
            list_changes=AsyncMock(side_effect=GoogleCalendarAuthError("401")),
            refresh_access_token=AsyncMock(side_effect=GoogleCalendarAuthError("401 refresh")),
        )

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _poll_calendar_inbound_async(settings=settings)
            # Second sweep: the connection is now status='disconnected', so
            # CalendarConnectionRepository.list_connected() structurally
            # excludes it — list_changes/refresh must NOT be called again.
            await _poll_calendar_inbound_async(settings=settings)

        assert client.list_changes.await_count == 1
        assert client.refresh_access_token.await_count == 1

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            notifs = await _fetch_notifications(session, user_id=fx.assignee_id)
        assert len(notifs) == 1, "no duplicate notification across two sweeps"

        # Defense in depth: the internal guard itself, called twice directly
        # on the SAME already-disconnected in-memory connection object.
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            conn_repo = CalendarConnectionRepository(session)
            connection = await conn_repo.get_active_connection(
                user_id=fx.assignee_id, provider="google_calendar"
            )
            assert connection is not None
            assert connection.status == "disconnected"

            svc = CalendarService(session, settings=settings)
            first = await svc._auto_disconnect(connection)  # noqa: SLF001
            second = await svc._auto_disconnect(connection)  # noqa: SLF001
        assert first == []
        assert second == []


# ---------------------------------------------------------------------------
# Concurrent edit — most-recent-wins + conflict logging (both directions)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_concurrent_edit_google_wins_applies_update_and_logs_conflict(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("conflict-google-wins", crypto=crypto) as fx:
        original_due = _utcnow() + datetime.timedelta(days=1)
        sync_point = _utcnow() - datetime.timedelta(hours=2)
        task_edited_at = _utcnow() - datetime.timedelta(hours=1)  # AFTER sync_point
        google_edited_at = _utcnow()  # AFTER task_edited_at -> Google wins
        google_due = original_due + datetime.timedelta(hours=5)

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
                name="Conflict target (google wins)",
                due_at=original_due,
                updated_at=task_edited_at,
            )
            await _insert_mapping(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                user_id=fx.assignee_id,
                task_id=task_id,
                google_event_id="evt-conflict-gw",
                etag='"etag-old"',
                updated_at=sync_point,
            )

        event = _google_event(
            event_id="evt-conflict-gw",
            updated=google_edited_at,
            due_at=google_due,
            etag='"etag-new"',
        )
        client = _make_mock_client(list_changes=AsyncMock(return_value=([event], "TOK")))

        with caplog.at_level(logging.WARNING), patch(
            f"{_SVC_MOD}.get_google_calendar_client", return_value=client
        ):
            await _poll_calendar_inbound_async(settings=settings)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_row = await _fetch_task(session, task_id)
            mapping_row = await _fetch_live_mapping(
                session, task_id=task_id, user_id=fx.assignee_id
            )

        assert task_row.due_at is not None
        assert abs((task_row.due_at - google_due).total_seconds()) < 1, "Google's due_at applied"
        assert mapping_row.etag == '"etag-new"'

        conflict_lines = [
            r.getMessage()
            for r in caplog.records
            if "calendar_sync: inbound conflict" in r.getMessage()
        ]
        assert len(conflict_lines) == 1
        assert str(task_id) in conflict_lines[0]
        assert "evt-conflict-gw" in conflict_lines[0]
        assert "winner=google" in conflict_lines[0]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_concurrent_edit_task_wins_is_skipped_and_logs_conflict(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("conflict-task-wins", crypto=crypto) as fx:
        original_due = _utcnow() + datetime.timedelta(days=1)
        sync_point = _utcnow() - datetime.timedelta(hours=3)
        google_edited_at = _utcnow() - datetime.timedelta(hours=2)  # AFTER sync_point
        # task_edited_at is AFTER google_edited_at -> task wins the conflict.
        task_edited_at = _utcnow() - datetime.timedelta(minutes=5)
        google_due = original_due + datetime.timedelta(hours=5)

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
                name="Conflict target (task wins)",
                due_at=original_due,
                updated_at=task_edited_at,
            )
            await _insert_mapping(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                user_id=fx.assignee_id,
                task_id=task_id,
                google_event_id="evt-conflict-tw",
                etag='"etag-old"',
                updated_at=sync_point,
            )

        event = _google_event(
            event_id="evt-conflict-tw",
            updated=google_edited_at,
            due_at=google_due,
            etag='"etag-new"',
        )
        client = _make_mock_client(list_changes=AsyncMock(return_value=([event], "TOK")))

        with caplog.at_level(logging.WARNING), patch(
            f"{_SVC_MOD}.get_google_calendar_client", return_value=client
        ):
            await _poll_calendar_inbound_async(settings=settings)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_row = await _fetch_task(session, task_id)
            mapping_row = await _fetch_live_mapping(
                session, task_id=task_id, user_id=fx.assignee_id
            )

        assert abs((task_row.due_at - original_due).total_seconds()) < 1, (
            "task wins -> due_at must stay UNCHANGED (outbound will reconcile)"
        )
        assert mapping_row.etag == '"etag-old"', "skip must not touch the mapping"

        conflict_lines = [
            r.getMessage()
            for r in caplog.records
            if "calendar_sync: inbound conflict" in r.getMessage()
        ]
        assert len(conflict_lines) == 1
        assert "winner=task" in conflict_lines[0]


# ---------------------------------------------------------------------------
# 410 syncToken expired -> full resync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_token_expired_triggers_full_resync() -> None:
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace(
        "resync", crypto=crypto, sync_token="STALE-SYNC-TOKEN"
    ) as fx:
        client = _make_mock_client(
            list_changes=AsyncMock(
                side_effect=[
                    GoogleCalendarSyncTokenExpiredError("410 gone"),
                    ([], "FRESH-SYNC-TOKEN"),
                ]
            )
        )

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _poll_calendar_inbound_async(settings=settings)

        assert client.list_changes.await_count == 2
        first_call, second_call = client.list_changes.call_args_list
        assert first_call.kwargs["sync_token"] == "STALE-SYNC-TOKEN"
        assert second_call.kwargs["sync_token"] is None

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            conn_row = await _fetch_connection(session, fx.assignee_id)
        assert conn_row.sync_token == "FRESH-SYNC-TOKEN"
        assert conn_row.status == "connected"


# ---------------------------------------------------------------------------
# Successful poll persists the new sync_token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_successful_poll_persists_new_sync_token() -> None:
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace("persist-token", crypto=crypto) as fx:
        client = _make_mock_client(list_changes=AsyncMock(return_value=([], "TOK-999")))

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _poll_calendar_inbound_async(settings=settings)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            conn_row = await _fetch_connection(session, fx.assignee_id)

        assert conn_row.sync_token == "TOK-999"
        assert conn_row.status == "connected"
        assert conn_row.last_synced_at is not None
        assert conn_row.last_error is None


# ---------------------------------------------------------------------------
# Beat wiring
# ---------------------------------------------------------------------------


def test_beat_wiring_registered() -> None:
    """celery_app must carry the inbound-poll beat entry and the task name
    must be registered — mirrors ``test_recurring_tasks.py::
    test_beat_wiring_registered`` (P3)."""
    import app.workers.tasks.calendar_sync  # noqa: F401
    from app.workers.celery_app import celery_app

    assert "calendar-poll-inbound-every-10-minutes" in celery_app.conf.beat_schedule, (
        "celery_app.conf.beat_schedule is missing the inbound-poll entry — "
        "app/workers/celery_app.py must import app/workers/schedules.py so "
        "the beat_schedule assignment actually runs (P3)."
    )
    entry = celery_app.conf.beat_schedule["calendar-poll-inbound-every-10-minutes"]
    assert entry["task"] == "calendar.poll_calendar_inbound"
    assert "calendar.poll_calendar_inbound" in celery_app.tasks
    assert "calendar.sync_task_outbound" in celery_app.tasks


# ---------------------------------------------------------------------------
# H2 — no decrypted token value is ever logged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_h2_no_secrets_in_logs_across_poll_refresh_and_disconnect(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    secret_access_1 = "SECRET-ACCESS-1-do-not-log-9f8e7d"
    secret_refresh_1 = "SECRET-REFRESH-1-do-not-log-1a2b3c"
    secret_new_access_1 = "SECRET-NEW-ACCESS-1-do-not-log-5x6y7z"
    secret_new_refresh_1 = "SECRET-NEW-REFRESH-1-do-not-log-4d5e6f"

    secret_access_2 = "SECRET-ACCESS-2-do-not-log-aa11bb"
    secret_refresh_2 = "SECRET-REFRESH-2-do-not-log-cc22dd"

    expired_at = _utcnow() - datetime.timedelta(minutes=5)

    # Connection 1: naturally-expired token -> _ensure_fresh_access_token
    # performs a normal refresh, then a benign update event is applied.
    async with _seeded_workspace(
        "h2-refresh",
        crypto=crypto,
        access_token=secret_access_1,
        refresh_token=secret_refresh_1,
        token_expires_at=expired_at,
    ) as fx1:
        due = _utcnow() + datetime.timedelta(days=1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_id_1 = await _insert_task(
                session,
                org_id=fx1.org_id,
                ws_id=fx1.ws_id,
                owner_user_id=fx1.owner_id,
                assignee_user_id=fx1.assignee_id,
                pipeline_id=fx1.pipeline_id,
                stage_id=fx1.todo_stage_id,
                name="H2 refresh target",
                due_at=due,
                updated_at=_utcnow() - datetime.timedelta(hours=1),
            )
            await _insert_mapping(
                session,
                org_id=fx1.org_id,
                ws_id=fx1.ws_id,
                user_id=fx1.assignee_id,
                task_id=task_id_1,
                google_event_id="evt-h2-refresh",
                updated_at=_utcnow() - datetime.timedelta(hours=2),
            )

        from app.integrations.google_calendar import GoogleCalendarTokens

        event = _google_event(
            event_id="evt-h2-refresh", updated=_utcnow(), due_at=due + datetime.timedelta(hours=1)
        )
        client1 = _make_mock_client(
            list_changes=AsyncMock(return_value=([event], "TOK-H2-1")),
            refresh_access_token=AsyncMock(
                return_value=GoogleCalendarTokens(
                    access_token=secret_new_access_1,
                    refresh_token=secret_new_refresh_1,
                    expires_at=_utcnow() + datetime.timedelta(hours=1),
                    scope="https://www.googleapis.com/auth/calendar.events",
                )
            ),
        )

        # Connection 2: not expired locally, but Google rejects it (401) ->
        # forced-refresh retry (also secret tokens) -> persistent -> disconnect.
        async with _seeded_workspace(
            "h2-disconnect",
            crypto=crypto,
            access_token=secret_access_2,
            refresh_token=secret_refresh_2,
        ) as fx2:
            due2 = _utcnow() + datetime.timedelta(days=1)
            async with _new_session() as session, session.begin():
                await _set_bypass(session)
                task_id_2 = await _insert_task(
                    session,
                    org_id=fx2.org_id,
                    ws_id=fx2.ws_id,
                    owner_user_id=fx2.owner_id,
                    assignee_user_id=fx2.assignee_id,
                    pipeline_id=fx2.pipeline_id,
                    stage_id=fx2.todo_stage_id,
                    name="H2 disconnect target",
                    due_at=due2,
                )
                await _insert_mapping(
                    session,
                    org_id=fx2.org_id,
                    ws_id=fx2.ws_id,
                    user_id=fx2.assignee_id,
                    task_id=task_id_2,
                    google_event_id="evt-h2-disconnect",
                )

            client2 = _make_mock_client(
                list_changes=AsyncMock(side_effect=GoogleCalendarAuthError("401")),
                refresh_access_token=AsyncMock(
                    side_effect=GoogleCalendarAuthError("401 refresh — revoked")
                ),
            )

            with caplog.at_level(logging.DEBUG):
                with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client1):
                    await _poll_calendar_inbound_async(settings=settings)
                with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client2):
                    await _poll_calendar_inbound_async(settings=settings)

    secrets = [
        secret_access_1,
        secret_refresh_1,
        secret_new_access_1,
        secret_new_refresh_1,
        secret_access_2,
        secret_refresh_2,
    ]
    for record in caplog.records:
        message = record.getMessage()
        for secret in secrets:
            assert secret not in message, f"secret leaked into logs: {secret!r}"


# ---------------------------------------------------------------------------
# R4 isolation — two connections swept in ONE poll_inbound() call
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_cross_workspace_and_cross_user_isolation() -> None:
    from app.workers.tasks.calendar_sync import _poll_calendar_inbound_async

    settings = _test_settings()
    crypto = TokenCrypto(settings.token_encryption_key)

    async with _seeded_workspace(
        "r4-a", crypto=crypto, access_token="ACCESS-A", refresh_token="REFRESH-A"
    ) as fx_a, _seeded_workspace(
        "r4-b", crypto=crypto, access_token="ACCESS-B", refresh_token="REFRESH-B"
    ) as fx_b:
        original_due_a = _utcnow() + datetime.timedelta(days=1)
        original_due_b = _utcnow() + datetime.timedelta(days=2)
        google_due_a = original_due_a + datetime.timedelta(hours=6)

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
                due_at=original_due_a,
                updated_at=_utcnow() - datetime.timedelta(hours=3),
            )
            await _insert_mapping(
                session,
                org_id=fx_a.org_id,
                ws_id=fx_a.ws_id,
                user_id=fx_a.assignee_id,
                task_id=task_a,
                google_event_id="evt-r4-a",
                updated_at=_utcnow() - datetime.timedelta(hours=4),
            )
            task_b = await _insert_task(
                session,
                org_id=fx_b.org_id,
                ws_id=fx_b.ws_id,
                owner_user_id=fx_b.owner_id,
                assignee_user_id=fx_b.assignee_id,
                pipeline_id=fx_b.pipeline_id,
                stage_id=fx_b.todo_stage_id,
                name="Workspace B task — must stay untouched",
                due_at=original_due_b,
            )
            await _insert_mapping(
                session,
                org_id=fx_b.org_id,
                ws_id=fx_b.ws_id,
                user_id=fx_b.assignee_id,
                task_id=task_b,
                google_event_id="evt-r4-b",
            )

        event_a = _google_event(event_id="evt-r4-a", updated=_utcnow(), due_at=google_due_a)

        async def _list_changes(access_token: str, *_args: Any, **_kwargs: Any):
            if access_token == "ACCESS-A":
                return [event_a], "TOK-A"
            if access_token == "ACCESS-B":
                return [], "TOK-B"
            return [], None  # defensive: ignore any unrelated stray connection

        client = _make_mock_client(list_changes=AsyncMock(side_effect=_list_changes))

        with patch(f"{_SVC_MOD}.get_google_calendar_client", return_value=client):
            await _poll_calendar_inbound_async(settings=settings)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            task_a_row = await _fetch_task(session, task_a)
            task_b_row = await _fetch_task(session, task_b)
            conn_b = await _fetch_connection(session, fx_b.assignee_id)

        assert abs((task_a_row.due_at - google_due_a).total_seconds()) < 1, (
            "workspace A's task must be updated from its OWN connection's event"
        )
        assert abs((task_b_row.due_at - original_due_b).total_seconds()) < 1, (
            "workspace B's task must remain COMPLETELY untouched by A's sync"
        )
        assert crypto.decrypt(conn_b.access_token_encrypted) == "ACCESS-B", (
            "workspace B's connection token must remain its own, unmodified value"
        )
