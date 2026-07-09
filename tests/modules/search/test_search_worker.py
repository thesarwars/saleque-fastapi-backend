"""Integration tests for search-index Celery worker tasks (EPIC-13, T3).

Strategy
--------
The worker's async body (_index_record_async / _index_records_bulk_async) calls
``async_session_factory()`` from ``app.db.session``.  That factory is bound to
the module-level engine, which ties it to the event loop at import time.
pytest-asyncio creates a new loop per test, so calling the factory directly
causes "Future attached to a different loop" errors.

Solution (mirrors test_timer_watchdog.py): patch ``app.db.session.async_session_factory``
with a per-test NullPool factory, then call the private async body functions
directly.  The real DB is still used, so the full projection → upsert/delete
path is exercised end-to-end.

All id values use ``uuid.uuid7()`` per project convention.

Test inventory
--------------
1. test_upsert_creates_row          — fresh lead → search_index row appears
2. test_upsert_updates_row          — title changes → search row reflects new title
3. test_delete_op_removes_row       — op="delete" → row gone
4. test_soft_delete_removes_row     — lead gets deleted_at → upsert op removes search row
5. test_bulk_upsert                 — index_records_bulk upserts multiple leads
6. test_bulk_delete                 — index_records_bulk deletes multiple rows
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import patch

import pytest
from app.core.name_utils import split_full_name
from app.workers.tasks.search import _index_record_async, _index_records_bulk_async
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB connection
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

# Patch targets: use the name as bound in the worker module, not the origin
# module, because the worker does `from app.db.session import async_session_factory`
# which creates a local reference in app.workers.tasks.search.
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
# Minimal task stub (satisfies task.retry() call signature without Celery)
# ---------------------------------------------------------------------------


class _FakeTask:
    """Stub passed as ``task=`` to the async body helpers."""

    def retry(self, *, exc: Exception) -> Exception:  # noqa: ANN001
        """Return the exception so the caller can re-raise it."""
        return exc


_TASK = _FakeTask()


# ---------------------------------------------------------------------------
# RLS token stub — set_rls_bypass returns a token, reset_rls_context takes it
# ---------------------------------------------------------------------------

_FAKE_TOKEN = object()


# ---------------------------------------------------------------------------
# DB setup helpers — mirrors test_projection.py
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


async def _get_search_row(session: AsyncSession, record_id: uuid.UUID) -> dict | None:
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
    ws_id: uuid.UUID,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Delete test rows in dependency order."""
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
# Helper: run the worker body with the session factory patched to NullPool
# ---------------------------------------------------------------------------


async def _run_index_record(
    kind: str, record_id: uuid.UUID, ws_id: uuid.UUID, op: str
) -> dict:
    factory = _make_factory()
    with (
        patch(_SESSION_FACTORY_PATCH, factory),
        patch(_SET_BYPASS_PATCH, return_value=_FAKE_TOKEN),
        patch(_RESET_CTX_PATCH),
    ):
        return await _index_record_async(kind, str(record_id), str(ws_id), op, task=_TASK)


async def _run_index_bulk(
    record_ids: list[uuid.UUID], kind: str, ws_id: uuid.UUID, op: str
) -> dict:
    factory = _make_factory()
    with (
        patch(_SESSION_FACTORY_PATCH, factory),
        patch(_SET_BYPASS_PATCH, return_value=_FAKE_TOKEN),
        patch(_RESET_CTX_PATCH),
    ):
        return await _index_records_bulk_async(
            [str(rid) for rid in record_ids], kind, str(ws_id), op, task=_TASK
        )


# ---------------------------------------------------------------------------
# Test 1: upsert creates a search_index row for a freshly-inserted lead
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_upsert_creates_row() -> None:
    """Running index_record with op='upsert' creates a search_index row."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        lead_id = await _insert_lead(
            session,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            full_name="Alice Smith",
            company_name="Acme Corp",
        )

    result = await _run_index_record("lead", lead_id, ws_id, "upsert")

    assert result["op"] == "upsert"
    assert result["record_id"] == str(lead_id)

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        found = await _get_search_row(session, lead_id)
        await _cleanup(session, lead_ids=[lead_id], ws_id=ws_id, org_id=org_id, user_id=user_id)

    assert found is not None
    assert found["record_kind"] == "lead"
    assert found["title"] == "Alice Smith"


# ---------------------------------------------------------------------------
# Test 2: upsert updates the row when source title changes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_upsert_updates_row() -> None:
    """Re-running index_record after a source title change updates the search row."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        lead_id = await _insert_lead(
            session,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            full_name="Old Name",
        )

    # First index pass
    await _run_index_record("lead", lead_id, ws_id, "upsert")

    # Update the source lead's name
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(
            text(
                "UPDATE leads SET full_name = 'New Name', updated_at = now() WHERE id = :id"
            ),
            {"id": str(lead_id)},
        )

    # Second index pass — should overwrite the row
    await _run_index_record("lead", lead_id, ws_id, "upsert")

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        found = await _get_search_row(session, lead_id)
        await _cleanup(session, lead_ids=[lead_id], ws_id=ws_id, org_id=org_id, user_id=user_id)

    assert found is not None
    assert found["title"] == "New Name"


# ---------------------------------------------------------------------------
# Test 3: delete op removes the row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_delete_op_removes_row() -> None:
    """Running index_record with op='delete' removes the search_index row."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        lead_id = await _insert_lead(
            session,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
        )

    # First upsert so the row exists
    await _run_index_record("lead", lead_id, ws_id, "upsert")

    # Now delete
    result = await _run_index_record("lead", lead_id, ws_id, "delete")

    assert result["op"] == "delete"

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        found = await _get_search_row(session, lead_id)
        await _cleanup(session, lead_ids=[lead_id], ws_id=ws_id, org_id=org_id, user_id=user_id)

    assert found is None


# ---------------------------------------------------------------------------
# Test 4: soft-delete → search row is removed via upsert op
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_soft_delete_removes_row() -> None:
    """When source row has deleted_at set, upsert op removes the search row."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        lead_id = await _insert_lead(
            session,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            full_name="Soon Gone",
        )

    # Index the live lead
    await _run_index_record("lead", lead_id, ws_id, "upsert")

    # Soft-delete the lead in the source table
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(
            text("UPDATE leads SET deleted_at = now() WHERE id = :id"),
            {"id": str(lead_id)},
        )

    # Run upsert op again — projection returns None → search row deleted
    result = await _run_index_record("lead", lead_id, ws_id, "upsert")

    assert result["op"] == "delete_on_missing"

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        found = await _get_search_row(session, lead_id)
        await _cleanup(session, lead_ids=[lead_id], ws_id=ws_id, org_id=org_id, user_id=user_id)

    assert found is None


# ---------------------------------------------------------------------------
# Test 5: bulk upsert indexes multiple leads in one task
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_upsert() -> None:
    """index_records_bulk upserts multiple records in one transaction."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        lead_ids = []
        for i in range(3):
            lid = await _insert_lead(
                session,
                org_id=org_id,
                ws_id=ws_id,
                user_id=user_id,
                full_name=f"Bulk Lead {i}",
            )
            lead_ids.append(lid)

    result = await _run_index_bulk(lead_ids, "lead", ws_id, "upsert")

    assert result["upserted"] == 3
    assert result["deleted"] == 0

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        found_titles = []
        for lid in lead_ids:
            row = await _get_search_row(session, lid)
            if row:
                found_titles.append(row["title"])
        await _cleanup(session, lead_ids=lead_ids, ws_id=ws_id, org_id=org_id, user_id=user_id)

    assert len(found_titles) == 3
    for i in range(3):
        assert f"Bulk Lead {i}" in found_titles


# ---------------------------------------------------------------------------
# Test 6: bulk delete removes multiple rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_delete() -> None:
    """index_records_bulk with op='delete' removes all specified search rows."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        lead_ids = []
        for i in range(2):
            lid = await _insert_lead(
                session,
                org_id=org_id,
                ws_id=ws_id,
                user_id=user_id,
                full_name=f"Bulk Delete Lead {i}",
            )
            lead_ids.append(lid)

    # Upsert them first
    await _run_index_bulk(lead_ids, "lead", ws_id, "upsert")

    # Now bulk-delete them
    result = await _run_index_bulk(lead_ids, "lead", ws_id, "delete")

    assert result["deleted"] == 2
    assert result["upserted"] == 0

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        still_present = []
        for lid in lead_ids:
            row = await _get_search_row(session, lid)
            if row:
                still_present.append(row)
        await _cleanup(session, lead_ids=lead_ids, ws_id=ws_id, org_id=org_id, user_id=user_id)

    assert still_present == []
