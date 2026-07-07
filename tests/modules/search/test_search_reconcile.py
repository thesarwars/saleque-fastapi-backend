"""Integration tests for the search.reconcile Celery task (EPIC-13, T6).

Strategy
--------
Call ``_reconcile_async`` directly, patching ``async_session_factory`` with a
per-test NullPool factory — the same technique used in ``test_search_worker.py``.
The real PostgreSQL database is used so the full projection → upsert → prune
path is exercised end-to-end.

All id values use ``uuid.uuid7()`` per project convention.

Test inventory
--------------
1. test_reconcile_corrects_drift   — stale search_index row is overwritten with
                                     the current source projection.
2. test_reconcile_prunes_orphan    — orphan search_index row (no matching source)
                                     is deleted by the prune pass.
3. test_reconcile_prunes_soft_deleted — soft-deleted source row leaves an orphan
                                        search_index row → reconcile prunes it.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import patch

import pytest
from app.core.name_utils import split_full_name
from app.workers.tasks.search import _reconcile_async
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB connection
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

# Patch targets — same convention as test_search_worker.py
_SESSION_FACTORY_PATCH = "app.workers.tasks.search.async_session_factory"
_SET_BYPASS_PATCH = "app.workers.tasks.search.set_rls_bypass"
_RESET_CTX_PATCH = "app.workers.tasks.search.reset_rls_context"

# ---------------------------------------------------------------------------
# Per-test NullPool session factory
# ---------------------------------------------------------------------------


def _make_factory() -> async_sessionmaker:
    """Return a fresh NullPool async_sessionmaker for the current event loop."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Direct session for setup/teardown — always NullPool."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Minimal task stub
# ---------------------------------------------------------------------------


class _FakeTask:
    def retry(self, *, exc: Exception) -> Exception:  # noqa: ANN001
        return exc


_TASK = _FakeTask()

_FAKE_TOKEN = object()

# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _insert_parents(
    session: AsyncSession,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert org + workspace + user; return (org_id, ws_id, user_id)."""
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = uuid.uuid7()
    slug_suffix = uuid.uuid4().hex[:8]  # uuid4 for random suffix only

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


async def _insert_lead(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    full_name: str = "Alice Smith",
    company_name: str | None = "Acme Corp",
    soft_deleted: bool = False,
) -> uuid.UUID:
    """Insert a minimal lead row; return its id."""
    lead_id = uuid.uuid7()
    deleted_clause = "now()" if soft_deleted else "NULL"
    first_name, middle_name, last_name = split_full_name(full_name)
    await session.execute(
        text(
            f"""
            INSERT INTO leads (id, organization_id, workspace_id, owner_user_id,
                               first_name, middle_name, last_name, full_name, company_name,
                               deleted_at, updated_at, created_at)
            VALUES (:id, :org, :ws, :owner, :first_name, :middle_name, :last_name, :name, :company,
                    {deleted_clause}, now(), now())
            """  # noqa: S608
        ),
        {
            "id": str(lead_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(user_id),
            "first_name": first_name,
            "middle_name": middle_name,
            "last_name": last_name,
            "name": full_name,
            "company": company_name,
        },
    )
    return lead_id


async def _write_stale_search_row(
    session: AsyncSession,
    *,
    record_id: uuid.UUID,
    ws_id: uuid.UUID,
    stale_title: str,
) -> None:
    """Directly write a search_index row with a known-stale title (bypasses projection)."""
    await session.execute(
        text(
            """
            INSERT INTO search_index
                (id, workspace_id, record_kind, record_id, title, updated_at)
            VALUES
                (:id, :ws, 'lead', :rid, :title, now())
            ON CONFLICT (id) DO UPDATE
                SET title = EXCLUDED.title
            """
        ),
        {
            "id": str(record_id),
            "ws": str(ws_id),
            "rid": str(record_id),
            "title": stale_title,
        },
    )


async def _write_orphan_search_row(
    session: AsyncSession,
    *,
    orphan_id: uuid.UUID,
    ws_id: uuid.UUID,
) -> None:
    """Write a search_index row for a record_id that has no matching source row."""
    await session.execute(
        text(
            """
            INSERT INTO search_index
                (id, workspace_id, record_kind, record_id, title, updated_at)
            VALUES
                (:id, :ws, 'lead', :rid, 'Orphan Row', now())
            """
        ),
        {
            "id": str(orphan_id),
            "ws": str(ws_id),
            "rid": str(orphan_id),
        },
    )


async def _get_search_row(
    session: AsyncSession, record_id: uuid.UUID
) -> dict | None:
    """Fetch a search_index row by id; return dict or None."""
    await _set_bypass(session)
    result = await session.execute(
        text("SELECT id, title, record_kind FROM search_index WHERE id = :id"),
        {"id": str(record_id)},
    )
    row = result.fetchone()
    if row is None:
        return None
    return {"id": row.id, "title": row.title, "record_kind": row.record_kind}


async def _cleanup(
    session: AsyncSession,
    *,
    lead_ids: list[uuid.UUID] | None = None,
    orphan_ids: list[uuid.UUID] | None = None,
    ws_id: uuid.UUID,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Delete test rows in dependency order."""
    for oid in orphan_ids or []:
        await session.execute(
            text("DELETE FROM search_index WHERE id = :id"), {"id": str(oid)}
        )
    for lid in lead_ids or []:
        await session.execute(
            text("DELETE FROM search_index WHERE id = :id"), {"id": str(lid)}
        )
        await session.execute(
            text("DELETE FROM leads WHERE id = :id"), {"id": str(lid)}
        )
    await session.execute(
        text("DELETE FROM workspaces WHERE id = :id"), {"id": str(ws_id)}
    )
    await session.execute(
        text("DELETE FROM organizations WHERE id = :id"), {"id": str(org_id)}
    )
    await session.execute(
        text("DELETE FROM users WHERE id = :id"), {"id": str(user_id)}
    )


# ---------------------------------------------------------------------------
# Helper: run the reconcile body with patched session factory
# ---------------------------------------------------------------------------


async def _run_reconcile() -> dict:
    factory = _make_factory()
    with (
        patch(_SESSION_FACTORY_PATCH, factory),
        patch(_SET_BYPASS_PATCH, return_value=_FAKE_TOKEN),
        patch(_RESET_CTX_PATCH),
    ):
        return await _reconcile_async(task=_TASK)


# ---------------------------------------------------------------------------
# Test 1: drift → reconcile → converge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_reconcile_corrects_drift() -> None:
    """A stale search_index title is overwritten with the current source projection."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        lead_id = await _insert_lead(
            session,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            full_name="Current Name",
            company_name="Acme Corp",
        )
        # Write a deliberately stale search_index row for this lead
        await _write_stale_search_row(
            session,
            record_id=lead_id,
            ws_id=ws_id,
            stale_title="STALE TITLE",
        )

    # Verify the stale title is actually in the DB before reconcile
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        before = await _get_search_row(session, lead_id)
    assert before is not None
    assert before["title"] == "STALE TITLE"

    # Run reconcile — step 1 should re-project the live lead and overwrite the row
    result = await _run_reconcile()

    assert result["upserted"] >= 1

    # Verify the title now matches the source
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        after = await _get_search_row(session, lead_id)
        await _cleanup(
            session,
            lead_ids=[lead_id],
            ws_id=ws_id,
            org_id=org_id,
            user_id=user_id,
        )

    assert after is not None
    assert after["title"] == "Current Name"


# ---------------------------------------------------------------------------
# Test 2: orphan prune — search row with no matching source is deleted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_reconcile_prunes_orphan() -> None:
    """An orphan search_index row (no matching source record) is deleted."""
    # We need parent rows for workspace FK on search_index
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        # Create an orphan id that has NO matching leads row
        orphan_id = uuid.uuid7()
        await _write_orphan_search_row(
            session,
            orphan_id=orphan_id,
            ws_id=ws_id,
        )

    # Verify the orphan row exists before reconcile
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        before = await _get_search_row(session, orphan_id)
    assert before is not None
    assert before["title"] == "Orphan Row"

    # Run reconcile — step 2 (prune) should delete the orphan
    result = await _run_reconcile()

    assert result["pruned"] >= 1

    # Verify the orphan row is gone
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        after = await _get_search_row(session, orphan_id)
        await _cleanup(
            session,
            orphan_ids=[orphan_id],  # already deleted, but cleanup is safe
            ws_id=ws_id,
            org_id=org_id,
            user_id=user_id,
        )

    assert after is None


# ---------------------------------------------------------------------------
# Test 3: soft-deleted source → orphan search row is pruned
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_reconcile_prunes_soft_deleted_source() -> None:
    """A search_index row whose source lead has deleted_at set is pruned."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        # Insert a soft-deleted lead
        lead_id = await _insert_lead(
            session,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            full_name="Soon Gone",
            soft_deleted=True,
        )
        # Simulate a stale/leftover search row for that soft-deleted lead
        await _write_stale_search_row(
            session,
            record_id=lead_id,
            ws_id=ws_id,
            stale_title="Leftover Row",
        )

    # Verify the search row exists before reconcile
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        before = await _get_search_row(session, lead_id)
    assert before is not None

    # Run reconcile — step 1 will NOT upsert (project_record returns None for
    # soft-deleted), and step 2 (prune) must delete the stale row
    result = await _run_reconcile()

    assert result["pruned"] >= 1

    # Verify the row is gone
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        after = await _get_search_row(session, lead_id)
        await _cleanup(
            session,
            lead_ids=[lead_id],
            ws_id=ws_id,
            org_id=org_id,
            user_id=user_id,
        )

    assert after is None
