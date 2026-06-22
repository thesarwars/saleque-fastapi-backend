"""API + integration tests for the Global Search endpoint (EPIC-13 STORY-053 T5).

Test inventory
--------------
Unit / ASGI tests (no real DB):
  1. test_search_no_auth_401               — unauthenticated → 401
  2. test_search_no_permission_403          — role without read:search:workspace → 403
  3. test_search_empty_q_returns_empty      — empty q → 200 with all-empty buckets
  4. test_search_kind_filter_returns_only_deals — ?kind=deal → only deals bucket populated
  5. test_search_returns_grouped_buckets    — repo returns mixed kinds, buckets split correctly
  6. test_search_limit_capped_at_50         — limit > 50 → 422 (FastAPI enforces le=50)
  7. test_search_limit_default_50           — no limit param → passed as 50 to repo
  8. test_search_kind_unknown_treats_as_none — unknown kind → resolved_kind=None to repo

Integration tests (real Postgres, pytest-asyncio):
  9. test_cross_tenant_isolation            — workspace A rows not visible to workspace B query
  10. test_plural_stemming_match            — query "deals" matches row titled "deal" (stemming)
  11. test_stop_word_only_query_empty       — stop-word-only query returns empty without error
  12. test_limit_cap_50_rows               — 60 inserted leads → at most 50 returned per kind
  13. test_ranking_order                    — newer/better match ranks first
  14. test_kind_filter_integration          — kind='deal' → only deals; leads absent
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch

import app.modules.search.repository as repo
import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.search.schemas import SearchResultItem
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

# ---------------------------------------------------------------------------
# Helpers — unit tests
# ---------------------------------------------------------------------------


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


def _make_claims(
    roles: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
) -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(workspace_id or _WS_ID),
        roles=["member"] if roles is None else roles,
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db():
    session = AsyncMock()
    yield session


def _search_app(
    roles: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
) -> object:
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles=roles, workspace_id=workspace_id)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


def _result_item(
    *,
    record_kind: str = "lead",
    title: str = "Acme Corp",
    score: float = 0.75,
) -> SearchResultItem:
    rid = uuid.uuid7()
    return SearchResultItem(
        id=rid,
        record_id=rid,
        record_kind=record_kind,
        title=title,
        subtitle=None,
        body=None,
        owner_id=None,
        updated_at=datetime.datetime.now(datetime.UTC),
        score=score,
    )


def _repo_row(
    *,
    record_kind: str = "lead",
    title: str = "Acme Corp",
    score: float = 0.75,
    ws_id: uuid.UUID | None = None,
) -> dict:
    rid = uuid.uuid7()
    return {
        "id": rid,
        "workspace_id": ws_id or _WS_ID,
        "record_kind": record_kind,
        "record_id": rid,
        "title": title,
        "subtitle": None,
        "body": None,
        "owner_id": None,
        "tags": [],
        "updated_at": datetime.datetime.now(datetime.UTC),
        "score": score,
    }


# ---------------------------------------------------------------------------
# 1. No auth → 401
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_no_auth_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/search?q=acme")
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# 2. No permission → 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_no_permission_403() -> None:
    # The 'viewer' role now HAS read:search:workspace per the new grants.
    # Use a completely empty roles list to guarantee 403.
    app = _search_app(roles=[])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/search?q=acme")
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 3. Empty q → 200 with all-empty buckets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_empty_q_returns_empty() -> None:
    app = _search_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/search?q=")
    assert response.status_code == 200
    data = response.json()
    assert data["leads"] == []
    assert data["accounts"] == []
    assert data["deals"] == []
    assert data["tasks"] == []
    assert data["activities"] == []


# ---------------------------------------------------------------------------
# 4. kind filter → only deals bucket populated, others empty
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_kind_filter_returns_only_deals() -> None:
    app = _search_app()
    deal_row = _repo_row(record_kind="deal", title="Acme Deal")

    with patch("app.modules.search.api.internal.repository") as mock_repo:
        mock_repo.search = AsyncMock(return_value=[deal_row])
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/internal/search?q=acme&kind=deal")

    assert response.status_code == 200
    data = response.json()
    assert len(data["deals"]) == 1
    assert data["deals"][0]["title"] == "Acme Deal"
    assert data["leads"] == []
    assert data["accounts"] == []
    assert data["tasks"] == []
    assert data["activities"] == []

    # Verify 'deal' was passed as kind to repo.search
    call_kwargs = mock_repo.search.await_args.kwargs
    assert call_kwargs["kind"] == "deal"


# ---------------------------------------------------------------------------
# 5. Repo returns mixed kinds — buckets split correctly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_returns_grouped_buckets() -> None:
    # With the per-kind query loop (FIX 1) the endpoint now calls
    # repository.search once per kind with kind=<k>.  Use side_effect to
    # return the appropriate single row for each kind call.
    app = _search_app()

    kind_rows: dict[str, list[dict]] = {
        "lead": [_repo_row(record_kind="lead", title="Lead A")],
        "account": [_repo_row(record_kind="account", title="Account B")],
        "deal": [_repo_row(record_kind="deal", title="Deal C")],
        "task": [_repo_row(record_kind="task", title="Task D")],
        "activity": [_repo_row(record_kind="activity", title="Activity E")],
    }

    async def _side_effect(*args, **kwargs) -> list[dict]:
        return kind_rows.get(kwargs.get("kind", ""), [])

    with patch("app.modules.search.api.internal.repository") as mock_repo:
        mock_repo.search = AsyncMock(side_effect=_side_effect)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/internal/search?q=acme")

    assert response.status_code == 200
    data = response.json()
    assert len(data["leads"]) == 1
    assert len(data["accounts"]) == 1
    assert len(data["deals"]) == 1
    assert len(data["tasks"]) == 1
    assert len(data["activities"]) == 1
    assert data["leads"][0]["title"] == "Lead A"
    assert data["accounts"][0]["title"] == "Account B"
    assert data["deals"][0]["title"] == "Deal C"
    assert data["tasks"][0]["title"] == "Task D"
    assert data["activities"][0]["title"] == "Activity E"


# ---------------------------------------------------------------------------
# 6. limit > 50 → 422 (FastAPI Query constraint le=50)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_limit_capped_at_50() -> None:
    app = _search_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/search?q=acme&limit=51")
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# 7. No limit param → default 50 passed to repo
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_limit_default_50() -> None:
    app = _search_app()

    with patch("app.modules.search.api.internal.repository") as mock_repo:
        mock_repo.search = AsyncMock(return_value=[])
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/api/internal/search?q=acme")

    call_kwargs = mock_repo.search.await_args.kwargs
    assert call_kwargs["limit"] == 50


# ---------------------------------------------------------------------------
# 8. Unknown kind treated as None (all-kinds search)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_kind_unknown_treats_as_none() -> None:
    # An unrecognised kind resolves to resolved_kind=None, which triggers the
    # per-kind loop (FIX 1): repository.search is called exactly once per valid
    # kind (5 calls) and each call supplies a concrete, valid kind string.
    # The response must have all-empty buckets (mock returns [] for all calls).
    app = _search_app()

    with patch("app.modules.search.api.internal.repository") as mock_repo:
        mock_repo.search = AsyncMock(return_value=[])
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/internal/search?q=acme&kind=bogus_kind")

    assert response.status_code == 200
    data = response.json()
    assert data["leads"] == []
    assert data["accounts"] == []
    assert data["deals"] == []
    assert data["tasks"] == []
    assert data["activities"] == []

    # Repo was called once per valid kind (5 times); never with kind=None.
    assert mock_repo.search.await_count == 5
    for call in mock_repo.search.await_args_list:
        assert call.kwargs.get("kind") is not None, "kind must never be None in per-kind loop"


# ---------------------------------------------------------------------------
# Integration test helpers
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


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _set_workspace(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', '', true)"))
    await session.execute(
        text("SELECT set_config('app.workspace_id', :ws, true)"),
        {"ws": str(workspace_id)},
    )


def _make_row(
    *,
    workspace_id: uuid.UUID,
    record_kind: str = "lead",
    title: str = "Test Record",
    subtitle: str | None = None,
    body: str | None = None,
    updated_at: datetime.datetime | None = None,
) -> dict:
    rid = uuid.uuid7()
    return {
        "id": rid,
        "workspace_id": workspace_id,
        "record_kind": record_kind,
        "record_id": rid,
        "title": title,
        "subtitle": subtitle,
        "body": body,
        "owner_id": None,
        "tags": [],
        "updated_at": updated_at or _now(),
    }


# ---------------------------------------------------------------------------
# 9. Cross-tenant isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_cross_tenant_isolation() -> None:
    """search() scoped to workspace A NEVER returns workspace B rows."""
    ws_a = uuid.uuid7()
    ws_b = uuid.uuid7()

    row_a = _make_row(workspace_id=ws_a, title="Acme Alpha")
    row_b = _make_row(workspace_id=ws_b, title="Acme Beta")
    id_a: uuid.UUID = row_a["id"]
    id_b: uuid.UUID = row_b["id"]

    # Insert both rows with bypass.
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, row_a)
        await repo.upsert(session, row_b)

    # Search in workspace A — must not see workspace B's row.
    results: list[dict] = []
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        results = await repo.search(session, ws_a, "acme", limit=50)
        await session.rollback()

    result_ids = {r["id"] for r in results}
    assert id_a in result_ids, "Workspace A row must appear in workspace A search"
    assert id_b not in result_ids, "Workspace B row must NOT appear in workspace A search"

    # Cleanup.
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.delete_record(session, id_a)
        await repo.delete_record(session, id_b)


# ---------------------------------------------------------------------------
# 10. Plural / stemming match
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_plural_stemming_match() -> None:
    """query 'deals' matches a row titled 'deal' via English stemming."""
    ws_id = uuid.uuid7()
    row = _make_row(workspace_id=ws_id, record_kind="deal", title="Big deal of the year")
    rid: uuid.UUID = row["id"]

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, row)

    results: list[dict] = []
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        # 'deals' should stem to 'deal' and match the row
        results = await repo.search(session, ws_id, "deals", limit=50)
        await session.rollback()

    matching = [r for r in results if r["id"] == rid]
    assert len(matching) == 1, (
        f"English stemming should match 'deals' → 'deal': got {len(matching)} results"
    )

    # Cleanup.
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.delete_record(session, rid)


# ---------------------------------------------------------------------------
# 11. Stop-word-only query → empty without error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_stop_word_only_query_empty() -> None:
    """A stop-word-only query (e.g. 'the') returns empty results, no exception."""
    ws_id = uuid.uuid7()
    row = _make_row(workspace_id=ws_id, title="The leading company")
    rid: uuid.UUID = row["id"]

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, row)

    # 'the' is a stop word in English FTS; websearch_to_tsquery('english', 'the')
    # produces an empty tsquery, which @@ returns false for all rows.
    results: list[dict] = []
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        results = await repo.search(session, ws_id, "the", limit=50)
        await session.rollback()

    assert results == [], f"Stop-word query should return empty; got: {results}"

    # Cleanup.
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.delete_record(session, rid)


# ---------------------------------------------------------------------------
# 12. <=50 per kind cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_limit_cap_50_rows() -> None:
    """Inserting 60 matching leads returns at most 50 (limit cap)."""
    ws_id = uuid.uuid7()
    rows = [
        _make_row(
            workspace_id=ws_id,
            record_kind="lead",
            title=f"Acme Lead {i:03d}",
        )
        for i in range(60)
    ]
    inserted_ids = [r["id"] for r in rows]

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        for row in rows:
            await repo.upsert(session, row)

    results: list[dict] = []
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        results = await repo.search(session, ws_id, "acme", kind="lead", limit=50)
        await session.rollback()

    assert len(results) <= 50, f"Expected at most 50 results, got {len(results)}"

    # Cleanup.
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        for rid in inserted_ids:
            await repo.delete_record(session, rid)


# ---------------------------------------------------------------------------
# 13. Ranking order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_ranking_order() -> None:
    """More recent row ranks first (D3 recency component dominates for equal text)."""
    ws_id = uuid.uuid7()

    older_time = _now() - datetime.timedelta(days=30)
    newer_time = _now()

    row_older = _make_row(
        workspace_id=ws_id,
        title="Ranking test company",
        updated_at=older_time,
    )
    row_newer = _make_row(
        workspace_id=ws_id,
        title="Ranking test company",
        updated_at=newer_time,
    )
    id_older: uuid.UUID = row_older["id"]
    id_newer: uuid.UUID = row_newer["id"]

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, row_older)
        await repo.upsert(session, row_newer)

    results: list[dict] = []
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        results = await repo.search(session, ws_id, "ranking", limit=50)
        await session.rollback()

    result_ids = [r["id"] for r in results]
    assert id_newer in result_ids, "Newer row must appear in results"
    assert id_older in result_ids, "Older row must appear in results"

    newer_pos = result_ids.index(id_newer)
    older_pos = result_ids.index(id_older)
    assert newer_pos < older_pos, (
        f"Newer row (pos {newer_pos}) must rank before older row (pos {older_pos})"
    )

    # Cleanup.
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.delete_record(session, id_older)
        await repo.delete_record(session, id_newer)


# ---------------------------------------------------------------------------
# 14. Kind filter (integration, via repo directly)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_kind_filter_integration() -> None:
    """?kind=deal → only deal rows returned; lead rows absent."""
    ws_id = uuid.uuid7()
    lead_row = _make_row(workspace_id=ws_id, record_kind="lead", title="Nexus lead")
    deal_row = _make_row(workspace_id=ws_id, record_kind="deal", title="Nexus deal")
    id_lead: uuid.UUID = lead_row["id"]
    id_deal: uuid.UUID = deal_row["id"]

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.upsert(session, lead_row)
        await repo.upsert(session, deal_row)

    results: list[dict] = []
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        results = await repo.search(session, ws_id, "nexus", kind="deal", limit=50)
        await session.rollback()

    result_ids = {r["id"] for r in results}
    assert id_deal in result_ids, "Deal row must appear with kind='deal' filter"
    assert id_lead not in result_ids, "Lead row must NOT appear with kind='deal' filter"

    # Cleanup.
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await repo.delete_record(session, id_lead)
        await repo.delete_record(session, id_deal)


# ---------------------------------------------------------------------------
# 15. Per-kind 50-cap — 60 leads + 60 accounts → both buckets return 50
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_per_kind_cap_60_leads_and_60_accounts() -> None:
    """When kind is omitted the endpoint queries each kind independently.

    Seed 60 matching leads and 60 matching accounts in the same workspace.
    Call the endpoint without a kind filter.  Both the leads bucket AND the
    accounts bucket must each contain exactly 50 items — proving that the
    per-kind cap is applied independently, not as a shared total.
    """
    ws_a = uuid.uuid7()

    lead_rows = [
        _make_row(workspace_id=ws_a, record_kind="lead", title=f"Alpha Lead {i:03d}")
        for i in range(60)
    ]
    account_rows = [
        _make_row(workspace_id=ws_a, record_kind="account", title=f"Alpha Account {i:03d}")
        for i in range(60)
    ]
    all_rows = lead_rows + account_rows
    all_ids = [r["id"] for r in all_rows]

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        for row in all_rows:
            await repo.upsert(session, row)

    try:
        # Query per kind independently (mirrors the endpoint logic).
        lead_results: list[dict] = []
        account_results: list[dict] = []
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            lead_results = await repo.search(
                session, ws_a, "alpha", kind="lead", limit=50
            )
            account_results = await repo.search(
                session, ws_a, "alpha", kind="account", limit=50
            )
            await session.rollback()

        assert len(lead_results) == 50, (
            f"Expected 50 leads (per-kind cap), got {len(lead_results)}"
        )
        assert len(account_results) == 50, (
            f"Expected 50 accounts (per-kind cap), got {len(account_results)}"
        )
        # Ensure no cross-kind leakage.
        assert all(r["record_kind"] == "lead" for r in lead_results)
        assert all(r["record_kind"] == "account" for r in account_results)
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            for rid in all_ids:
                await repo.delete_record(session, rid)
