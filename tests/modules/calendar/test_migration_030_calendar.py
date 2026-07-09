"""Migration tests for EPIC-19 (STORY-072) migration 030 — calendar_connections
(USER-scoped) + calendar_events_sync (WORKSPACE-scoped) RLS.

Verifies, after migration 030 is applied:
  - ``pg_class.relforcerowsecurity`` is TRUE for BOTH tables (ENABLE alone is
    not enough — the app connects as the table-owner role ``saleque``, which
    bypasses RLS unless FORCE is also set).
  - The partial UNIQUE indexes
    (``uq_calendar_connections_user_provider_active``,
    ``uq_calendar_events_sync_task_user_active``) exist — these are the ON
    CONFLICT upsert targets T8/T9 rely on.
  - ``calendar_connections`` (R1 — USER-scoped-global, mirrors
    ``web_push_subscriptions``): a connection owned by user A is invisible
    when the session's ``app.user_id`` is set to user B.
  - ``calendar_events_sync`` (R1 — WORKSPACE-scoped, mirrors
    ``workspace_integrations``): a mapping in workspace A is invisible when
    the session's ``app.workspace_id`` is set to workspace B.

Why a non-superuser role is required for the live isolation checks
---------------------------------------------------------------------
The ``saleque`` DB user is the table owner, which PostgreSQL treats as a
superuser for RLS purposes — superusers bypass FORCE ROW LEVEL SECURITY
unless the session explicitly issues ``SET LOCAL ROLE`` to a non-superuser.
This mirrors ``tests/workers/test_reports_rls.py`` and
``tests/modules/task/test_migration_029_recurrence.py`` exactly: create the
transient NOSUPERUSER role ``saleque_rls_verify`` (skip if the DB user lacks
CREATEROLE), seed rows in bypass mode, then prove isolation under the role.

All primary keys use ``uuid.uuid7()`` per project convention (``uuid.uuid4()``
is used only for random string suffixes, never as an id). Test cleanup
issues bypass-mode DELETEs for the transient rows it created — this does not
violate the "no hard deletes" application rule, which governs app
service/repository code, not throwaway test fixtures.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB connection — same convention as the other RLS migration tests
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_RLS_TEST_ROLE = "saleque_rls_verify"


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------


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
    """Enable RLS bypass for setup/teardown transactions."""
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _insert_user(session: AsyncSession, *, label: str) -> uuid.UUID:
    """Insert a bare user row; return its id (uuid7)."""
    user_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for random suffix only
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
            "email": f"{slug}@rls-calendar-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_org_ws_user(
    session: AsyncSession, *, label: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert org + workspace + user; return (org_id, ws_id, user_id)."""
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = await _insert_user(session, label=label)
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
            "owner": str(user_id),
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, now(), now())
            """
        ),
        {
            "id": str(ws_id),
            "org_id": str(org_id),
            "name": f"{label} WS",
            "slug": f"ws-{slug}",
        },
    )
    return org_id, ws_id, user_id


async def _insert_pipeline_and_stage(
    session: AsyncSession, *, org_id: uuid.UUID, ws_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a minimal task pipeline + stage; return (pipeline_id, stage_id)."""
    pipeline_id = uuid.uuid7()
    stage_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO pipelines (id, organization_id, workspace_id, name, kind,
                                   is_default, created_at, updated_at)
            VALUES (:id, :org, :ws, 'Test Calendar Pipeline', 'task', false, now(), now())
            """
        ),
        {"id": str(pipeline_id), "org": str(org_id), "ws": str(ws_id)},
    )
    await session.execute(
        text(
            """
            INSERT INTO pipeline_stages (id, pipeline_id, workspace_id, name,
                                         position, is_default, is_terminal, win,
                                         created_at, updated_at)
            VALUES (:id, :pipeline, :ws, 'Test Stage', 1, false, false, false,
                    now(), now())
            """
        ),
        {"id": str(stage_id), "pipeline": str(pipeline_id), "ws": str(ws_id)},
    )
    return pipeline_id, stage_id


async def _insert_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    owner_user_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    stage_id: uuid.UUID,
    name: str,
) -> uuid.UUID:
    """Insert a minimal task row (all NOT NULL columns populated); return its id."""
    task_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO tasks (id, organization_id, workspace_id, owner_user_id,
                               pipeline_id, stage_id, name, updated_at, created_at)
            VALUES (:id, :org, :ws, :owner, :pipeline, :stage, :name, now(), now())
            """
        ),
        {
            "id": str(task_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(owner_user_id),
            "pipeline": str(pipeline_id),
            "stage": str(stage_id),
            "name": name,
        },
    )
    return task_id


async def _insert_connection(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    status: str = "connected",
) -> uuid.UUID:
    """Insert a minimal calendar_connections row; return its id (uuid7)."""
    connection_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO calendar_connections
                (id, user_id, provider, status, created_at, updated_at)
            VALUES (:id, :user_id, 'google_calendar', :status, now(), now())
            """
        ),
        {"id": str(connection_id), "user_id": str(user_id), "status": status},
    )
    return connection_id


async def _insert_event_sync(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    task_id: uuid.UUID,
    status: str = "synced",
) -> uuid.UUID:
    """Insert a minimal calendar_events_sync row; return its id (uuid7)."""
    mapping_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO calendar_events_sync
                (id, organization_id, workspace_id, user_id, task_id, status,
                 created_at, updated_at)
            VALUES (:id, :org, :ws, :user_id, :task_id, :status, now(), now())
            """
        ),
        {
            "id": str(mapping_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "user_id": str(user_id),
            "task_id": str(task_id),
            "status": status,
        },
    )
    return mapping_id


# ---------------------------------------------------------------------------
# Non-superuser role management
# ---------------------------------------------------------------------------


async def _ensure_rls_role(session: AsyncSession, *, tables: list[str]) -> None:
    """Create the non-superuser role and grant SELECT on *tables* (idempotent)."""
    await session.execute(
        text(
            f"""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_roles WHERE rolname = '{_RLS_TEST_ROLE}'
                ) THEN
                    CREATE ROLE {_RLS_TEST_ROLE} NOSUPERUSER NOCREATEDB
                        NOCREATEROLE NOLOGIN;
                END IF;
            END
            $$;
            """
        )
    )
    for table in tables:
        await session.execute(text(f"GRANT SELECT ON {table} TO {_RLS_TEST_ROLE}"))


async def _drop_rls_role(session: AsyncSession, *, tables: list[str]) -> None:
    for table in tables:
        await session.execute(text(f"REVOKE SELECT ON {table} FROM {_RLS_TEST_ROLE}"))
    await session.execute(text(f"DROP ROLE IF EXISTS {_RLS_TEST_ROLE}"))


# ---------------------------------------------------------------------------
# pg_class flags — ENABLE + FORCE ROW LEVEL SECURITY (both tables)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("table_name", ["calendar_connections", "calendar_events_sync"])
async def test_force_row_level_security_enabled(table_name: str) -> None:
    """pg_class.relforcerowsecurity must be TRUE for both calendar tables.

    Without FORCE, the table-owner role (``saleque``, used by the API and
    workers) bypasses the RLS policy entirely — see migration
    030_epic19_calendar.
    """
    async with _new_session() as session, session.begin():
        row = await session.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity "
                "FROM pg_class WHERE relname = :table"
            ),
            {"table": table_name},
        )
        enabled, forced = row.one()
        assert enabled is True, f"{table_name} must have ROW LEVEL SECURITY enabled"
        assert forced is True, (
            f"{table_name} must have FORCE ROW LEVEL SECURITY "
            f"(got relforcerowsecurity={forced!r}). See migration "
            f"030_epic19_calendar."
        )


# ---------------------------------------------------------------------------
# Partial UNIQUE indexes — upsert conflict targets for T8 (connections) /
# T9 (event-sync mappings)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_partial_unique_indexes_exist() -> None:
    """Both partial UNIQUE indexes from migration 030 must exist.

    ``uq_calendar_connections_user_provider_active`` is the ON CONFLICT
    target for the T8 OAuth callback upsert (R3). ``uq_calendar_events_sync_
    task_user_active`` is the ON CONFLICT target for the T9 outbound sync
    upsert (D4/idempotency).
    """
    async with _new_session() as session, session.begin():
        result = await session.execute(
            text(
                "SELECT tablename, indexname FROM pg_indexes "
                "WHERE indexname IN ("
                "   'uq_calendar_connections_user_provider_active',"
                "   'uq_calendar_events_sync_task_user_active'"
                ")"
            )
        )
        rows = {(r.tablename, r.indexname) for r in result.all()}

    assert (
        "calendar_connections",
        "uq_calendar_connections_user_provider_active",
    ) in rows, "Missing partial UNIQUE index uq_calendar_connections_user_provider_active"
    assert (
        "calendar_events_sync",
        "uq_calendar_events_sync_task_user_active",
    ) in rows, "Missing partial UNIQUE index uq_calendar_events_sync_task_user_active"


# ---------------------------------------------------------------------------
# calendar_connections — USER-scoped isolation under a non-superuser role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_calendar_connections_user_isolation() -> None:
    """A connection owned by user A must be invisible when app.user_id=B.

    Setup
    -----
    user_a has one calendar_connections row ('connected').
    user_b has none — only used to supply a valid app.user_id context for
    the cross-user assertion.

    Assertions under SET LOCAL ROLE (non-superuser, subject to FORCE RLS)
    ----------------------------------------------------------------------
    - app.user_id=user_b -> COUNT(*) on calendar_connections must be 0 (the
      row belongs to user_a and must not leak into user_b's session).
    - app.user_id=user_a (sanity check) -> the seeded row IS visible,
      proving the zero count above is isolation, not an over-restrictive or
      broken policy.
    """
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        user_a = await _insert_user(session, label="rls-cal-conn-a")
        user_b = await _insert_user(session, label="rls-cal-conn-b")
        await _insert_connection(session, user_id=user_a)

    try:
        async with _new_session() as session, session.begin():
            await _ensure_rls_role(session, tables=["calendar_connections"])
    except Exception as exc:  # noqa: BLE001
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await session.execute(
                text("DELETE FROM calendar_connections WHERE user_id = :u"),
                {"u": str(user_a)},
            )
            await session.execute(
                text("DELETE FROM users WHERE id = ANY(:ids)"),
                {"ids": [str(user_a), str(user_b)]},
            )
        pytest.skip(
            f"Cannot create/grant non-superuser role '{_RLS_TEST_ROLE}': {exc!r}. "
            "DB-level RLS strict test requires CREATEROLE privilege."
        )

    cross_user_count: int = -1
    same_user_count: int = -1

    try:
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_b)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM calendar_connections WHERE deleted_at IS NULL")
            )
            cross_user_count = int(result.scalar_one())

        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_a)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM calendar_connections WHERE deleted_at IS NULL")
            )
            same_user_count = int(result.scalar_one())

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await session.execute(
                text("DELETE FROM calendar_connections WHERE user_id = :u"),
                {"u": str(user_a)},
            )
            await session.execute(
                text("DELETE FROM users WHERE id = ANY(:ids)"),
                {"ids": [str(user_a), str(user_b)]},
            )
        try:
            async with _new_session() as session, session.begin():
                await _drop_rls_role(session, tables=["calendar_connections"])
        except Exception:  # noqa: BLE001
            pass

    assert cross_user_count == 0, (
        f"Cross-user isolation FAILED: expected 0 calendar_connections rows "
        f"visible when app.user_id=user_b (the row belongs to user_a), got "
        f"{cross_user_count}. If count > 0, calendar_connections_user_access "
        f"is not DB-enforced for the table-owner role — verify FORCE ROW "
        f"LEVEL SECURITY is active (migration 030_epic19_calendar)."
    )
    assert same_user_count == 1, (
        f"Sanity check FAILED: the seeded connection should be visible under "
        f"its own user context (app.user_id=user_a), got {same_user_count}. "
        f"A 0 here means the policy is over-restrictive, not just isolating."
    )


# ---------------------------------------------------------------------------
# calendar_events_sync — WORKSPACE-scoped isolation under a non-superuser role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_calendar_events_sync_workspace_isolation() -> None:
    """A mapping in workspace A must be invisible when app.workspace_id=B.

    Setup
    -----
    Workspace A: one task + one calendar_events_sync mapping for it.
    Workspace B: no mappings — only used to supply a valid
    app.workspace_id / app.user_id context for the cross-workspace
    assertion.

    Assertions under SET LOCAL ROLE (non-superuser, subject to FORCE RLS)
    ----------------------------------------------------------------------
    - app.workspace_id=ws_b -> COUNT(*) on calendar_events_sync must be 0
      (the mapping lives in ws_a and must not leak into a ws_b session).
    - app.workspace_id=ws_a (sanity check) -> the seeded mapping IS
      visible, proving the zero count above is isolation, not an
      over-restrictive or broken policy.
    """
    async with _new_session() as session, session.begin():
        await _set_bypass(session)

        org_a, ws_a, user_a = await _insert_org_ws_user(session, label="rls-cal-sync-a")
        pipeline_a, stage_a = await _insert_pipeline_and_stage(
            session, org_id=org_a, ws_id=ws_a
        )
        task_id = await _insert_task(
            session,
            org_id=org_a,
            ws_id=ws_a,
            owner_user_id=user_a,
            pipeline_id=pipeline_a,
            stage_id=stage_a,
            name="Sync me to Google Calendar",
        )
        await _insert_event_sync(
            session, org_id=org_a, ws_id=ws_a, user_id=user_a, task_id=task_id
        )

        org_b, ws_b, user_b = await _insert_org_ws_user(session, label="rls-cal-sync-b")

    try:
        async with _new_session() as session, session.begin():
            await _ensure_rls_role(session, tables=["calendar_events_sync"])
    except Exception as exc:  # noqa: BLE001
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup_events_sync(
                session,
                ws_ids=[ws_a, ws_b],
                pipeline_ids=[pipeline_a],
                org_ids=[org_a, org_b],
                user_ids=[user_a, user_b],
            )
        pytest.skip(
            f"Cannot create/grant non-superuser role '{_RLS_TEST_ROLE}': {exc!r}. "
            "DB-level RLS strict test requires CREATEROLE privilege."
        )

    cross_ws_count: int = -1
    same_ws_count: int = -1

    try:
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.workspace_id', :ws, true)").bindparams(
                    ws=str(ws_b)
                )
            )
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_b)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM calendar_events_sync WHERE deleted_at IS NULL")
            )
            cross_ws_count = int(result.scalar_one())

        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.workspace_id', :ws, true)").bindparams(
                    ws=str(ws_a)
                )
            )
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_a)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM calendar_events_sync WHERE deleted_at IS NULL")
            )
            same_ws_count = int(result.scalar_one())

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup_events_sync(
                session,
                ws_ids=[ws_a, ws_b],
                pipeline_ids=[pipeline_a],
                org_ids=[org_a, org_b],
                user_ids=[user_a, user_b],
            )
        try:
            async with _new_session() as session, session.begin():
                await _drop_rls_role(session, tables=["calendar_events_sync"])
        except Exception:  # noqa: BLE001
            pass

    assert cross_ws_count == 0, (
        f"Cross-workspace isolation FAILED: expected 0 calendar_events_sync "
        f"rows visible when app.workspace_id=ws_b (the mapping lives in "
        f"ws_a), got {cross_ws_count}. If count > 0, "
        f"calendar_events_sync_workspace_access is not DB-enforced for the "
        f"table-owner role — verify FORCE ROW LEVEL SECURITY is active "
        f"(migration 030_epic19_calendar)."
    )
    assert same_ws_count == 1, (
        f"Sanity check FAILED: the seeded mapping should be visible under "
        f"its own workspace context (app.workspace_id=ws_a), got "
        f"{same_ws_count}. A 0 here means the policy is over-restrictive, "
        f"not just isolating."
    )


async def _cleanup_events_sync(
    session: AsyncSession,
    *,
    ws_ids: list[uuid.UUID],
    pipeline_ids: list[uuid.UUID],
    org_ids: list[uuid.UUID],
    user_ids: list[uuid.UUID],
) -> None:
    """Delete all seeded rows in FK dependency order (calendar_events_sync test)."""
    for ws_id in ws_ids:
        await session.execute(
            text("DELETE FROM calendar_events_sync WHERE workspace_id = :ws"),
            {"ws": str(ws_id)},
        )
    for ws_id in ws_ids:
        await session.execute(
            text("DELETE FROM tasks WHERE workspace_id = :ws"), {"ws": str(ws_id)}
        )
    for pipeline_id in pipeline_ids:
        await session.execute(
            text("DELETE FROM pipeline_stages WHERE pipeline_id = :p"),
            {"p": str(pipeline_id)},
        )
    for pipeline_id in pipeline_ids:
        await session.execute(
            text("DELETE FROM pipelines WHERE id = :p"), {"p": str(pipeline_id)}
        )
    for ws_id in ws_ids:
        await session.execute(
            text("DELETE FROM workspaces WHERE id = :ws"), {"ws": str(ws_id)}
        )
    for org_id in org_ids:
        await session.execute(
            text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)}
        )
    for user_id in user_ids:
        await session.execute(
            text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)}
        )
