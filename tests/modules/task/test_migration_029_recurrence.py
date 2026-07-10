"""Migration tests for EPIC-19 (STORY-073) migration 029 — task recurrence
columns + FORCE ROW LEVEL SECURITY retrofit on tasks/task_time_entries.

Verifies that after migration 029 is applied:
  - pg_class.relforcerowsecurity is TRUE for both `tasks` and
    `task_time_entries` (R2 — the real live RLS gap: 013_epic07_tasks.py
    enabled RLS but never forced it; 020_force_rls_leads_deals.py
    retrofitted leads/deals but missed tasks).
  - The `tasks_workspace_isolation` policy is actually DB-enforced: a task
    inserted in workspace A is invisible when the session's
    `app.workspace_id` is set to workspace B, even under a non-superuser
    role subject to FORCE RLS.

Why a non-superuser role is required
-------------------------------------
The `saleque` DB user is the table owner, which PostgreSQL treats as a
superuser for RLS purposes — superusers bypass FORCE ROW LEVEL SECURITY
unless the session explicitly issues `SET LOCAL ROLE` to a non-superuser.
This mirrors `tests/workers/test_reports_rls.py` exactly: create the
transient NOSUPERUSER role `saleque_rls_verify` (skip if the DB user lacks
CREATEROLE), seed rows in bypass mode, then prove isolation under the role.

All primary keys use uuid.uuid7() per project convention. Test cleanup
issues bypass-mode DELETEs for the transient rows it created — this does
not violate the "no hard deletes" application rule, which governs app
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
# DB connection — same as existing rls tests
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
            "email": f"{slug}@rls-tasks-test.example.com",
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
            VALUES (:id, :org, :ws, 'Test Task Pipeline', 'task', false, now(), now())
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


async def _cleanup(
    session: AsyncSession,
    *,
    ws_ids: list[uuid.UUID],
    pipeline_ids: list[uuid.UUID],
    org_ids: list[uuid.UUID],
    user_ids: list[uuid.UUID],
) -> None:
    """Delete all seeded rows in FK dependency order."""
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


# ---------------------------------------------------------------------------
# Non-superuser role management
# ---------------------------------------------------------------------------


async def _ensure_rls_role(session: AsyncSession) -> None:
    """Create the non-superuser role and grant SELECT on tasks (idempotent)."""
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
    await session.execute(text(f"GRANT SELECT ON tasks TO {_RLS_TEST_ROLE}"))


# ---------------------------------------------------------------------------
# pg_class flags — FORCE ROW LEVEL SECURITY retrofit (R2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("table_name", ["tasks", "task_time_entries"])
async def test_force_row_level_security_enabled(table_name: str) -> None:
    """pg_class.relforcerowsecurity must be TRUE after migration 029.

    013_epic07_tasks.py only ENABLEd RLS on these two tables;
    020_force_rls_leads_deals.py retrofitted leads/deals but missed tasks.
    Migration 029_epic19_task_recurrence closes that gap.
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
            f"(got relforcerowsecurity={forced!r}). Without FORCE, the table-owner "
            f"role ('saleque', used by the API and workers) bypasses the "
            f"workspace-isolation policy entirely — see migration "
            f"029_epic19_task_recurrence."
        )


# ---------------------------------------------------------------------------
# Live cross-workspace isolation under a non-superuser role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_tasks_force_rls_cross_workspace_isolation() -> None:
    """A task seeded in workspace A must be invisible when app.workspace_id=B.

    Setup
    -----
    Workspace A: one task ("Fix the bug").
    Workspace B: no tasks — only used to supply a valid app.workspace_id /
    app.user_id context for the cross-workspace assertion.

    Assertions under SET LOCAL ROLE (non-superuser, subject to FORCE RLS)
    ----------------------------------------------------------------------
    - app.workspace_id=ws_b -> COUNT(*) on tasks must be 0 (the task lives
      in ws_a and must not leak into a ws_b session, even though the
      connecting role is the table owner in every other test in this
      suite).
    - app.workspace_id=ws_a (sanity check) -> the seeded task IS visible,
      proving the zero count above is isolation, not an over-restrictive
      or broken policy.
    """
    async with _new_session() as session, session.begin():
        await _set_bypass(session)

        org_a, ws_a, user_a = await _insert_org_ws_user(session, label="rls-task-a")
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
            name="Fix the bug",
        )

        org_b, ws_b, user_b = await _insert_org_ws_user(session, label="rls-task-b")

    # -------------------------------------------------------------------
    # Create the non-superuser role (idempotent; skip if not permitted)
    # -------------------------------------------------------------------
    try:
        async with _new_session() as session, session.begin():
            await _ensure_rls_role(session)
    except Exception as exc:  # noqa: BLE001
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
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
        # -----------------------------------------------------------------
        # Cross-workspace: app.workspace_id=ws_b — the task lives in ws_a
        # and must be completely invisible.
        # -----------------------------------------------------------------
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
                text("SELECT COUNT(*) FROM tasks WHERE deleted_at IS NULL")
            )
            cross_ws_count = int(result.scalar_one())

        # -----------------------------------------------------------------
        # Same-workspace sanity check: the task IS visible in its own
        # workspace context (proves the zero count above is isolation).
        # -----------------------------------------------------------------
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
                text(
                    "SELECT COUNT(*) FROM tasks WHERE id = :id AND deleted_at IS NULL"
                ),
                {"id": str(task_id)},
            )
            same_ws_count = int(result.scalar_one())

    finally:
        # -----------------------------------------------------------------
        # Cleanup — always runs even if assertions fail
        # -----------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                ws_ids=[ws_a, ws_b],
                pipeline_ids=[pipeline_a],
                org_ids=[org_a, org_b],
                user_ids=[user_a, user_b],
            )
        try:
            async with _new_session() as session, session.begin():
                await session.execute(
                    text(f"REVOKE SELECT ON tasks FROM {_RLS_TEST_ROLE}")
                )
                await session.execute(text(f"DROP ROLE IF EXISTS {_RLS_TEST_ROLE}"))
        except Exception:  # noqa: BLE001
            pass

    # -----------------------------------------------------------------------
    # Cross-workspace isolation
    # -----------------------------------------------------------------------
    assert cross_ws_count == 0, (
        f"Cross-workspace isolation FAILED: expected 0 tasks visible when "
        f"app.workspace_id=ws_b (the seeded task lives in ws_a), got "
        f"{cross_ws_count}. If count > 0, tasks_workspace_isolation is not "
        f"DB-enforced for the table-owner role — verify FORCE ROW LEVEL "
        f"SECURITY is active (migration 029_epic19_task_recurrence)."
    )

    # -----------------------------------------------------------------------
    # Sanity check — same workspace context DOES see the task
    # -----------------------------------------------------------------------
    assert same_ws_count == 1, (
        f"Sanity check FAILED: the seeded task should be visible under its "
        f"own workspace context (app.workspace_id=ws_a), got {same_ws_count}. "
        f"A 0 here means the policy is over-restrictive, not just isolating."
    )
