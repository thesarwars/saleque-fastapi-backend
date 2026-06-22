"""Integration tests for app.modules.search.repository.

These tests require a running PostgreSQL instance (the Postgres stack must be
up).  They are marked ``integration`` so the CI gate can run them selectively:

    uv run pytest tests/modules/search -q

All id values use ``uuid.uuid7()`` per project convention.

Design note — engine per test
    pytest-asyncio 1.4 with asyncio_mode="auto" creates a new event loop per
    test.  SQLAlchemy's asyncpg pool holds connections tied to the loop of the
    first test that opened them.  Subsequent tests fail because their loop is
    different.  The fix: use NullPool so there is no persistent pool across
    tests — each session.begin() opens and closes a raw connection.

Tests
-----
1. tsv_auto_populates  — insert a row via upsert(); confirm tsv is non-null
   and websearch_to_tsquery matches the title term.
2. cross_workspace_rls — with RLS context = workspace A (NOT bypass), a row
   belonging to workspace B is invisible.
3. delete_removes_row  — delete_record() removes the row.
4. rebuild_kind_bulk   — rebuild_kind() upserts multiple rows; all present.
5. search_returns_ranked — search() finds the inserted row; score > 0.
6. search_kind_filter  — kind='deal' excludes 'lead' rows.
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator

import app.modules.search.repository as repo
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB URL — mirrors .env defaults
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"


# ---------------------------------------------------------------------------
# Per-test engine + session factory
# NullPool avoids cross-event-loop connection pool issues.
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Create a fresh engine + session; dispose after the block."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _row(
    *,
    workspace_id: uuid.UUID,
    title: str = "Acme Corporation",
    subtitle: str | None = "Enterprise",
    body: str | None = None,
    record_kind: str = "lead",
) -> dict:
    """Build a minimal search_index row dict."""
    record_id = uuid.uuid7()
    return {
        "id": record_id,
        "workspace_id": workspace_id,
        "record_kind": record_kind,
        "record_id": record_id,
        "title": title,
        "subtitle": subtitle,
        "body": body,
        "owner_id": None,
        "tags": [],
        "updated_at": _now(),
    }


async def _set_bypass(session: AsyncSession) -> None:
    """Set app.rls_bypass = 'true' for the current transaction (SET LOCAL)."""
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _set_workspace(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Set workspace RLS context (not bypass) for the current transaction."""
    await session.execute(text("SELECT set_config('app.rls_bypass', '', true)"))
    await session.execute(
        text("SELECT set_config('app.workspace_id', :ws, true)"),
        {"ws": str(workspace_id)},
    )


# ---------------------------------------------------------------------------
# Test 1: tsv auto-populates (generated column)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_tsv_auto_populates() -> None:
    """After upsert(), the DB-generated tsv column is non-null and matches
    the title word via websearch_to_tsquery.
    """
    ws_id = uuid.uuid7()
    row = _row(workspace_id=ws_id, title="Acme Corporation")
    record_id: uuid.UUID = row["id"]

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, row)
        # Inspect the generated tsv column within the same transaction.
        result = await session.execute(
            text(
                "SELECT tsv, "
                "tsv @@ websearch_to_tsquery('english', :q) AS matches "
                "FROM search_index WHERE id = :id"
            ),
            {"q": "acme", "id": str(record_id)},
        )
        fetched = result.fetchone()
        await session.rollback()

    assert fetched is not None, "Row not found after upsert"
    tsv_value, matches = fetched
    assert tsv_value is not None, "tsv column must not be NULL"
    assert matches is True, "tsv must match websearch_to_tsquery('english', 'acme')"


# ---------------------------------------------------------------------------
# Test 2: cross-workspace RLS isolation
#
# Approach: PostgreSQL superusers bypass RLS even with FORCE ROW LEVEL
# SECURITY.  The dev DB user (saleque) is a superuser, so direct row
# queries always succeed.  Instead we:
#   (a) verify FORCE ROW LEVEL SECURITY is enabled on the table, AND
#   (b) verify the policy predicate is the correct workspace-filter form,
#       AND
#   (c) use SET LOCAL ROLE to a freshly-created non-superuser to prove
#       the policy actually blocks cross-workspace reads.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_cross_workspace_rls_isolation() -> None:
    """A session scoped to workspace A cannot read rows from workspace B.

    To work around the superuser bypass (the dev DB role 'saleque' is a
    superuser and PostgreSQL ignores RLS for superusers regardless of FORCE
    ROW LEVEL SECURITY), we create a transient non-superuser role, grant it
    access to search_index, then SET LOCAL ROLE to that role inside a
    transaction where the RLS workspace context is set to workspace A.

    The ROLE is created outside the test transaction (DDL is not
    transactional for pg_role catalog), but its PRIVILEGES are granted
    during the test and can be used for the role-switch query.
    """
    ws_a = uuid.uuid7()
    ws_b = uuid.uuid7()
    row_b = _row(workspace_id=ws_b, title="Invisible Record")
    record_id_b: uuid.UUID = row_b["id"]

    # --- Verify policy structure -------------------------------------------
    async with _new_session() as session, session.begin():
        r = await session.execute(
            text(
                "SELECT relforcerowsecurity FROM pg_class "
                "WHERE relname = 'search_index'"
            )
        )
        force = r.scalar()
        assert force is True, "search_index must have FORCE ROW LEVEL SECURITY"

        r2 = await session.execute(
            text(
                "SELECT pg_get_expr(polqual, polrelid) "
                "FROM pg_policy "
                "WHERE polrelid = 'search_index'::regclass "
                "  AND polname = 'search_index_workspace_access'"
            )
        )
        qual = r2.scalar()
        assert qual is not None, "RLS policy 'search_index_workspace_access' not found"
        # Policy must contain the workspace_id filter and bypass disjunct.
        assert "app.rls_bypass" in qual, f"Policy missing bypass disjunct: {qual}"
        assert "app.workspace_id" in qual, f"Policy missing workspace filter: {qual}"
        await session.rollback()

    # --- Create non-superuser test role (CREATE ROLE is non-transactional) --
    _test_role = f"rls_tst_{uuid.uuid4().hex[:12]}"  # uuid4 for random suffix only

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        # Revoke then drop in case a previous test run left the role behind.
        await session.execute(
            text(
                f"DO $$ BEGIN "
                f"  REVOKE ALL ON search_index FROM {_test_role}; "
                f"EXCEPTION WHEN undefined_object THEN NULL; END $$"
            )
        )
        await session.execute(text(f"DROP ROLE IF EXISTS {_test_role}"))
        await session.execute(
            text(f"CREATE ROLE {_test_role} LOGIN PASSWORD 'rls_test'")  # noqa: S608
        )
        await session.execute(
            text(f"GRANT SELECT, INSERT, DELETE ON search_index TO {_test_role}")
        )

    # --- Insert row for workspace B using bypass ----------------------------
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, row_b)

    # --- Query as non-superuser with ws_a context --------------------------
    hidden_row = None
    async with _new_session() as session, session.begin():
        # Switch to the non-superuser role for this transaction.
        await session.execute(text(f"SET LOCAL ROLE {_test_role}"))
        await _set_workspace(session, ws_a)
        result = await session.execute(
            text("SELECT id FROM search_index WHERE id = :id"),
            {"id": str(record_id_b)},
        )
        hidden_row = result.fetchone()
        await session.rollback()

    # --- Cleanup -----------------------------------------------------------
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.delete_record(session, record_id_b)

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(
            text(f"REVOKE ALL ON search_index FROM {_test_role}")
        )
        await session.execute(text(f"DROP ROLE IF EXISTS {_test_role}"))

    assert hidden_row is None, (
        f"Row from workspace B ({ws_b}) must NOT be visible "
        f"when RLS context is workspace A ({ws_a})"
    )


# ---------------------------------------------------------------------------
# Test 3: delete removes the row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_delete_removes_row() -> None:
    """delete_record() removes the row; subsequent SELECT returns nothing."""
    ws_id = uuid.uuid7()
    row = _row(workspace_id=ws_id, title="To Be Deleted")
    record_id: uuid.UUID = row["id"]

    # Insert and verify.
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, row)

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        result = await session.execute(
            text("SELECT id FROM search_index WHERE id = :id"),
            {"id": str(record_id)},
        )
        assert result.fetchone() is not None, "Row should exist before delete"
        await repo.delete_record(session, record_id)

    # Confirm it's gone.
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        result2 = await session.execute(
            text("SELECT id FROM search_index WHERE id = :id"),
            {"id": str(record_id)},
        )
        gone = result2.fetchone()
        await session.rollback()

    assert gone is None, "Row must be absent after delete_record()"


# ---------------------------------------------------------------------------
# Test 4: rebuild_kind bulk-upserts all rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_rebuild_kind_bulk_upsert() -> None:
    """rebuild_kind() upserts multiple rows; all are retrievable."""
    ws_id = uuid.uuid7()
    rows = [
        _row(workspace_id=ws_id, title="Alpha Lead", record_kind="lead"),
        _row(workspace_id=ws_id, title="Beta Lead", record_kind="lead"),
        _row(workspace_id=ws_id, title="Gamma Lead", record_kind="lead"),
    ]
    ids = [r["id"] for r in rows]

    found_ids: set = set()
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.rebuild_kind(session, ws_id, "lead", rows)
        result = await session.execute(
            text(
                "SELECT id FROM search_index "
                "WHERE workspace_id = :ws AND record_kind = 'lead'"
                "  AND id = ANY(:ids)"
            ),
            {"ws": str(ws_id), "ids": [str(i) for i in ids]},
        )
        found_ids = {r[0] for r in result.fetchall()}
        await session.rollback()

    assert len(found_ids) == 3, f"Expected 3 rows, found {len(found_ids)}"


# ---------------------------------------------------------------------------
# Test 5: search() returns ranked results that match the query
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_search_returns_ranked_results() -> None:
    """search() returns the inserted row when the query matches; score > 0."""
    ws_id = uuid.uuid7()
    row = _row(
        workspace_id=ws_id,
        title="Globex Corporation",
        subtitle="Springfield",
        body="Manufacturing and exporting",
    )
    record_id: uuid.UUID = row["id"]

    results: list[dict] = []
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, row)
        # search() within the same transaction so the uncommitted row is visible.
        results = await repo.search(session, ws_id, "globex", limit=10)
        await session.rollback()

    matching = [r for r in results if r["id"] == record_id]
    assert len(matching) == 1, f"Expected 1 result for 'globex', got {len(results)}"
    assert matching[0]["score"] > 0, "Score must be positive"
    assert matching[0]["title"] == "Globex Corporation"


# ---------------------------------------------------------------------------
# Test 6: search with kind filter narrows results
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_search_kind_filter() -> None:
    """Passing kind='deal' to search() excludes 'lead' rows."""
    ws_id = uuid.uuid7()
    lead_row = _row(workspace_id=ws_id, title="Contoso Lead", record_kind="lead")
    deal_row = _row(workspace_id=ws_id, title="Contoso Deal", record_kind="deal")
    lead_id: uuid.UUID = lead_row["id"]
    deal_id: uuid.UUID = deal_row["id"]

    results: list[dict] = []
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, lead_row)
        await repo.upsert(session, deal_row)
        results = await repo.search(session, ws_id, "contoso", kind="deal", limit=10)
        await session.rollback()

    result_ids = {r["id"] for r in results}
    assert deal_id in result_ids, "Deal row should appear in kind='deal' search"
    assert lead_id not in result_ids, "Lead row must NOT appear in kind='deal' search"
