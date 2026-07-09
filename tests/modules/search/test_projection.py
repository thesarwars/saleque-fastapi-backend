"""Integration tests for app.modules.search.projection.

These tests require a running PostgreSQL instance.  They are marked
``integration`` and execute under RLS bypass, matching the same pattern as
``test_search_repository.py``.

Each test inserts the minimal rows needed into the source table (with required
parent rows in organizations/workspaces/users), calls ``project_record``, and
asserts the projected dict has the expected field values.

All id values use ``uuid.uuid7()`` per project convention.

Test inventory
--------------
 1. test_project_lead                 — title = full_name; subtitle = company_name
 2. test_project_lead_email_subtitle  — subtitle = email (company_name absent)
 3. test_project_lead_soft_deleted    — returns None for deleted_at IS NOT NULL
 4. test_project_account              — title = name; subtitle = industry
 5. test_project_account_soft_deleted — returns None
 6. test_project_deal                 — title = name; subtitle = contact_name
 7. test_project_deal_soft_deleted    — returns None
 8. test_project_task                 — title = name; subtitle = priority
 9. test_project_task_soft_deleted    — returns None
10. test_project_activity_subject     — title = subject (D4 fallback case a)
11. test_project_activity_body        — title = left(body,120) (D4 fallback case b)
12. test_project_activity_kind        — title = initcap(kind) (D4 fallback case c)
13. test_project_activity_soft_deleted — returns None
14. test_project_unknown_kind         — raises ValueError
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.modules.search.projection import project_record
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB URL — mirrors .env defaults used by other search tests
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

# ---------------------------------------------------------------------------
# Per-test engine + session factory (NullPool avoids cross-loop issues)
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# RLS helpers (identical to test_search_repository.py)
# ---------------------------------------------------------------------------


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


# ---------------------------------------------------------------------------
# Parent-row factory
#
# Source tables carry NOT-NULL FKs to organizations, workspaces, and users.
# We insert minimal parent rows and roll everything back at the end of the
# test, so no persistent state is left behind.
# ---------------------------------------------------------------------------


async def _insert_parents(
    session: AsyncSession,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert one organization, one workspace, and one user; return their ids.

    The inserts are done under RLS bypass and are meant to be rolled back after
    each test.
    """
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = uuid.uuid7()

    # Use a unique slug so repeated calls don't collide even if rollback fails.
    slug_suffix = uuid.uuid4().hex[:8]  # uuid4 for random suffix only

    # Insert user first — organizations.owner_user_id → users.id FK requires it.
    await session.execute(
        text(
            """
            INSERT INTO users
                (id, email, first_name, last_name, full_name, status, created_at, updated_at)
            VALUES (:id, :email, 'Test', 'User', 'Test User', 'active', now(), now())
            """
        ),
        {"id": str(user_id), "email": f"testuser-{slug_suffix}@example.com"},
    )
    await session.execute(
        text(
            """
            INSERT INTO organizations (id, name, slug, owner_user_id, created_at, updated_at)
            VALUES (:id, 'TestOrg', :slug, :owner, now(), now())
            """
        ),
        {"id": str(org_id), "slug": f"testorg-{slug_suffix}", "owner": str(user_id)},
    )
    await session.execute(
        text(
            """
            INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at)
            VALUES (:id, :org_id, 'TestWS', :slug, now(), now())
            """
        ),
        {"id": str(ws_id), "org_id": str(org_id), "slug": f"testws-{slug_suffix}"},
    )
    return org_id, ws_id, user_id


# ---------------------------------------------------------------------------
# Helper for pipeline/stage rows required by deals and tasks
# ---------------------------------------------------------------------------


async def _insert_pipeline_and_stage(
    session: AsyncSession,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a minimal pipeline and stage; return (pipeline_id, stage_id)."""
    pipeline_id = uuid.uuid7()
    stage_id = uuid.uuid7()

    await session.execute(
        text(
            """
            INSERT INTO pipelines (id, organization_id, workspace_id, name, kind,
                                   is_default, created_at, updated_at)
            VALUES (:id, :org, :ws, 'Test Pipeline', 'deal', false, now(), now())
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


# ---------------------------------------------------------------------------
# Test 1: lead — title = full_name; subtitle = company_name (present)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_lead() -> None:
    """project_record('lead', ...) returns title=full_name, subtitle=company_name."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        lead_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO leads (id, organization_id, workspace_id, owner_user_id,
                                   first_name, last_name, full_name, company_name,
                                   updated_at, created_at)
                VALUES
                    (:id, :org, :ws, :owner, 'Alice', 'Smith', 'Alice Smith', 'Acme Corp',
                     now(), now())
                """
            ),
            {"id": str(lead_id), "org": str(org_id), "ws": str(ws_id), "owner": str(user_id)},
        )

        result = await project_record(session, "lead", lead_id)
        await session.rollback()

    assert result is not None
    assert result["record_kind"] == "lead"
    assert result["record_id"] == lead_id
    assert result["title"] == "Alice Smith"
    assert result["subtitle"] == "Acme Corp"
    assert result["owner_id"] == user_id
    assert result["workspace_id"] == ws_id
    assert "tsv" not in result


# ---------------------------------------------------------------------------
# Test 2: lead — subtitle falls back to email when company_name is NULL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_lead_email_subtitle() -> None:
    """When company_name is NULL, subtitle falls back to email."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        lead_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO leads (id, organization_id, workspace_id, owner_user_id,
                                   first_name, last_name, full_name, email,
                                   updated_at, created_at)
                VALUES
                    (:id, :org, :ws, :owner, 'Bob', 'Jones', 'Bob Jones', 'bob@example.com',
                     now(), now())
                """
            ),
            {"id": str(lead_id), "org": str(org_id), "ws": str(ws_id), "owner": str(user_id)},
        )

        result = await project_record(session, "lead", lead_id)
        await session.rollback()

    assert result is not None
    assert result["title"] == "Bob Jones"
    assert result["subtitle"] == "bob@example.com"


# ---------------------------------------------------------------------------
# Test 3: lead — soft-deleted row returns None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_lead_soft_deleted() -> None:
    """project_record returns None for a soft-deleted lead."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        lead_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO leads (id, organization_id, workspace_id, owner_user_id,
                                   first_name, last_name, full_name,
                                   deleted_at, updated_at, created_at)
                VALUES
                    (:id, :org, :ws, :owner, 'Deleted', 'Person', 'Deleted Person',
                     now(), now(), now())
                """
            ),
            {"id": str(lead_id), "org": str(org_id), "ws": str(ws_id), "owner": str(user_id)},
        )

        result = await project_record(session, "lead", lead_id)
        await session.rollback()

    assert result is None


# ---------------------------------------------------------------------------
# Test 4: account — title = name; subtitle = industry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_account() -> None:
    """project_record('account', ...) returns title=name, subtitle=industry."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        account_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO accounts (id, organization_id, workspace_id, owner_user_id,
                                      name, industry, updated_at, created_at)
                VALUES (:id, :org, :ws, :owner, 'Globex Corp', 'Manufacturing', now(), now())
                """
            ),
            {
                "id": str(account_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "owner": str(user_id),
            },
        )

        result = await project_record(session, "account", account_id)
        await session.rollback()

    assert result is not None
    assert result["record_kind"] == "account"
    assert result["record_id"] == account_id
    assert result["title"] == "Globex Corp"
    assert result["subtitle"] == "Manufacturing"
    assert result["owner_id"] == user_id
    assert "tsv" not in result


# ---------------------------------------------------------------------------
# Test 5: account — soft-deleted returns None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_account_soft_deleted() -> None:
    """project_record returns None for a soft-deleted account."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        account_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO accounts (id, organization_id, workspace_id, owner_user_id,
                                      name, deleted_at, updated_at, created_at)
                VALUES (:id, :org, :ws, :owner, 'Dead Corp', now(), now(), now())
                """
            ),
            {
                "id": str(account_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "owner": str(user_id),
            },
        )

        result = await project_record(session, "account", account_id)
        await session.rollback()

    assert result is None


# ---------------------------------------------------------------------------
# Test 6: deal — title = name; subtitle = contact_name
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_deal() -> None:
    """project_record('deal', ...) returns title=name, subtitle=contact_name."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        pipeline_id, stage_id = await _insert_pipeline_and_stage(session, org_id, ws_id)

        deal_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO deals (id, organization_id, workspace_id, owner_user_id,
                                   pipeline_id, stage_id, name, contact_name,
                                   updated_at, created_at)
                VALUES (:id, :org, :ws, :owner, :pipeline, :stage,
                        'Big Deal', 'Jane Doe', now(), now())
                """
            ),
            {
                "id": str(deal_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "owner": str(user_id),
                "pipeline": str(pipeline_id),
                "stage": str(stage_id),
            },
        )

        result = await project_record(session, "deal", deal_id)
        await session.rollback()

    assert result is not None
    assert result["record_kind"] == "deal"
    assert result["record_id"] == deal_id
    assert result["title"] == "Big Deal"
    assert result["subtitle"] == "Jane Doe"
    assert result["owner_id"] == user_id
    assert "tsv" not in result


# ---------------------------------------------------------------------------
# Test 7: deal — soft-deleted returns None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_deal_soft_deleted() -> None:
    """project_record returns None for a soft-deleted deal."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        pipeline_id, stage_id = await _insert_pipeline_and_stage(session, org_id, ws_id)

        deal_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO deals (id, organization_id, workspace_id, owner_user_id,
                                   pipeline_id, stage_id, name, deleted_at,
                                   updated_at, created_at)
                VALUES (:id, :org, :ws, :owner, :pipeline, :stage,
                        'Gone Deal', now(), now(), now())
                """
            ),
            {
                "id": str(deal_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "owner": str(user_id),
                "pipeline": str(pipeline_id),
                "stage": str(stage_id),
            },
        )

        result = await project_record(session, "deal", deal_id)
        await session.rollback()

    assert result is None


# ---------------------------------------------------------------------------
# Test 8: task — title = name; subtitle = priority
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_task() -> None:
    """project_record('task', ...) returns title=name, subtitle=priority."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        pipeline_id, stage_id = await _insert_pipeline_and_stage(session, org_id, ws_id)

        task_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO tasks (id, organization_id, workspace_id, owner_user_id,
                                   pipeline_id, stage_id, name, priority,
                                   updated_at, created_at)
                VALUES (:id, :org, :ws, :owner, :pipeline, :stage,
                        'Fix the bug', 'High', now(), now())
                """
            ),
            {
                "id": str(task_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "owner": str(user_id),
                "pipeline": str(pipeline_id),
                "stage": str(stage_id),
            },
        )

        result = await project_record(session, "task", task_id)
        await session.rollback()

    assert result is not None
    assert result["record_kind"] == "task"
    assert result["record_id"] == task_id
    assert result["title"] == "Fix the bug"
    assert result["subtitle"] == "High"
    assert result["owner_id"] == user_id
    assert "tsv" not in result


# ---------------------------------------------------------------------------
# Test 9: task — soft-deleted returns None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_task_soft_deleted() -> None:
    """project_record returns None for a soft-deleted task."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        pipeline_id, stage_id = await _insert_pipeline_and_stage(session, org_id, ws_id)

        task_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO tasks (id, organization_id, workspace_id, owner_user_id,
                                   pipeline_id, stage_id, name,
                                   deleted_at, updated_at, created_at)
                VALUES (:id, :org, :ws, :owner, :pipeline, :stage,
                        'Old Task', now(), now(), now())
                """
            ),
            {
                "id": str(task_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "owner": str(user_id),
                "pipeline": str(pipeline_id),
                "stage": str(stage_id),
            },
        )

        result = await project_record(session, "task", task_id)
        await session.rollback()

    assert result is None


# ---------------------------------------------------------------------------
# Test 10: activity — D4 case (a): subject present → title = subject
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_activity_subject() -> None:
    """D4 fallback case (a): subject IS NOT NULL → title = subject."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        activity_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO activities (id, organization_id, workspace_id, actor_user_id,
                                        parent_kind, parent_id, kind, subject, body,
                                        updated_at, created_at)
                VALUES (:id, :org, :ws, :actor, 'lead', :parent,
                        'email', 'Re: Proposal', 'Body text', now(), now())
                """
            ),
            {
                "id": str(activity_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "actor": str(user_id),
                "parent": str(uuid.uuid7()),
            },
        )

        result = await project_record(session, "activity", activity_id)
        await session.rollback()

    assert result is not None
    assert result["record_kind"] == "activity"
    assert result["record_id"] == activity_id
    assert result["title"] == "Re: Proposal"
    assert result["subtitle"] == "email"
    assert result["body"] == "Body text"
    assert result["owner_id"] == user_id
    assert "tsv" not in result


# ---------------------------------------------------------------------------
# Test 11: activity — D4 case (b): subject NULL, body present → title = left(body,120)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_activity_body() -> None:
    """D4 fallback case (b): subject IS NULL, body IS NOT NULL → title = left(body, 120)."""
    long_body = "A" * 200
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        activity_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO activities (id, organization_id, workspace_id, actor_user_id,
                                        parent_kind, parent_id, kind, body,
                                        updated_at, created_at)
                VALUES (:id, :org, :ws, :actor, 'lead', :parent,
                        'note', :body, now(), now())
                """
            ),
            {
                "id": str(activity_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "actor": str(user_id),
                "parent": str(uuid.uuid7()),
                "body": long_body,
            },
        )

        result = await project_record(session, "activity", activity_id)
        await session.rollback()

    assert result is not None
    assert result["title"] == "A" * 120
    assert len(result["title"]) == 120
    assert result["subtitle"] == "note"


# ---------------------------------------------------------------------------
# Test 12: activity — D4 case (c): subject NULL, body NULL → title = initcap(kind)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_activity_kind() -> None:
    """D4 fallback case (c): subject IS NULL AND body IS NULL → title = initcap(kind)."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        activity_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO activities (id, organization_id, workspace_id, actor_user_id,
                                        parent_kind, parent_id, kind,
                                        updated_at, created_at)
                VALUES (:id, :org, :ws, :actor, 'lead', :parent,
                        'call', now(), now())
                """
            ),
            {
                "id": str(activity_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "actor": str(user_id),
                "parent": str(uuid.uuid7()),
            },
        )

        result = await project_record(session, "activity", activity_id)
        await session.rollback()

    assert result is not None
    # initcap('call') = 'Call'
    assert result["title"] == "Call"
    assert result["subtitle"] == "call"
    assert result["body"] is None


# ---------------------------------------------------------------------------
# Test 13: activity — soft-deleted returns None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_activity_soft_deleted() -> None:
    """project_record returns None for a soft-deleted activity."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        activity_id = uuid.uuid7()
        await session.execute(
            text(
                """
                INSERT INTO activities (id, organization_id, workspace_id, actor_user_id,
                                        parent_kind, parent_id, kind, subject,
                                        deleted_at, updated_at, created_at)
                VALUES (:id, :org, :ws, :actor, 'lead', :parent,
                        'note', 'Deleted note', now(), now(), now())
                """
            ),
            {
                "id": str(activity_id),
                "org": str(org_id),
                "ws": str(ws_id),
                "actor": str(user_id),
                "parent": str(uuid.uuid7()),
            },
        )

        result = await project_record(session, "activity", activity_id)
        await session.rollback()

    assert result is None


# ---------------------------------------------------------------------------
# Test 14: unknown kind — raises ValueError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_project_unknown_kind() -> None:
    """project_record raises ValueError for an unrecognised kind."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        with pytest.raises(ValueError, match="Unknown search record kind"):
            await project_record(session, "invoice", uuid.uuid7())
        await session.rollback()
