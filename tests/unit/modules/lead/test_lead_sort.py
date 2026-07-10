"""Unit tests — server-side sort for LeadRepository.list (EPIC-04).

Mirrors the AccountRepository sort implementation (updated_at | name |
last_activity): here the three options are updated_at (default), name, and
deal_potential — matching STORY-019's AC ("sort by last update, deal
potential, and name").

No DB required: session.execute is mocked and the generated SELECT is
inspected via .compile() (same technique as
tests/unit/modules/deal/test_deal_service.py::TestDealRepositoryFilters).
"""

from __future__ import annotations

import datetime
import types
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.modules.lead.repository import LeadRepository, _decode_cursor, _encode_cursor


@pytest.fixture
def ws_id() -> uuid.UUID:
    return uuid.uuid7()


def _mock_session(rows: list) -> AsyncMock:
    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    session.execute = AsyncMock(return_value=result)
    return session


def _fake_lead(
    *,
    full_name: str = "Alice Smith",
    updated_at: datetime.datetime | None = None,
    deal_potential_cents: int | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid7(),
        full_name=full_name,
        updated_at=updated_at or datetime.datetime.now(datetime.UTC),
        deal_potential_cents=deal_potential_cents,
    )


def _compiled(stmt) -> str:
    return str(stmt.compile(compile_kwargs={"literal_binds": False}))


# ---------------------------------------------------------------------------
# ORDER BY mapping per sort option
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_sort_orders_by_updated_at_desc(ws_id: uuid.UUID) -> None:
    session = _mock_session([])
    repo = LeadRepository(session)

    await repo.list(workspace_id=ws_id, limit=20)

    stmt = session.execute.call_args.args[0]
    compiled = _compiled(stmt)
    assert "leads.updated_at DESC" in compiled
    assert "leads.id DESC" in compiled


@pytest.mark.asyncio
async def test_sort_name_orders_by_full_name_asc(ws_id: uuid.UUID) -> None:
    session = _mock_session([])
    repo = LeadRepository(session)

    await repo.list(workspace_id=ws_id, sort="name", limit=20)

    stmt = session.execute.call_args.args[0]
    compiled = _compiled(stmt)
    assert "leads.full_name ASC" in compiled
    assert "leads.id ASC" in compiled


@pytest.mark.asyncio
async def test_sort_deal_potential_orders_by_coalesced_amount_desc(ws_id: uuid.UUID) -> None:
    session = _mock_session([])
    repo = LeadRepository(session)

    await repo.list(workspace_id=ws_id, sort="deal_potential", limit=20)

    stmt = session.execute.call_args.args[0]
    compiled = _compiled(stmt)
    assert "coalesce(leads.deal_potential_cents" in compiled.lower()
    assert "desc" in compiled.lower()
    assert "leads.id DESC" in compiled


# ---------------------------------------------------------------------------
# Cursor pivot — WHERE clause added when a cursor is supplied
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sort_name_cursor_adds_pivot_where(ws_id: uuid.UUID) -> None:
    session = _mock_session([])
    repo = LeadRepository(session)
    cursor = _encode_cursor("Alice Smith", uuid.uuid7())

    await repo.list(workspace_id=ws_id, sort="name", cursor=cursor, limit=20)

    stmt = session.execute.call_args.args[0]
    compiled = _compiled(stmt)
    assert "leads.full_name >" in compiled


@pytest.mark.asyncio
async def test_sort_deal_potential_cursor_adds_pivot_where(ws_id: uuid.UUID) -> None:
    session = _mock_session([])
    repo = LeadRepository(session)
    cursor = _encode_cursor("5000", uuid.uuid7())

    await repo.list(workspace_id=ws_id, sort="deal_potential", cursor=cursor, limit=20)

    stmt = session.execute.call_args.args[0]
    compiled = _compiled(stmt)
    assert "coalesce(leads.deal_potential_cents" in compiled.lower()


@pytest.mark.asyncio
async def test_default_sort_cursor_adds_pivot_where(ws_id: uuid.UUID) -> None:
    session = _mock_session([])
    repo = LeadRepository(session)
    cursor = _encode_cursor(datetime.datetime.now(datetime.UTC).isoformat(), uuid.uuid7())

    await repo.list(workspace_id=ws_id, cursor=cursor, limit=20)

    stmt = session.execute.call_args.args[0]
    compiled = _compiled(stmt)
    assert "leads.updated_at <" in compiled


# ---------------------------------------------------------------------------
# next_cursor — encodes the right pivot value per sort option
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_sort_next_cursor_encodes_updated_at(ws_id: uuid.UUID) -> None:
    rows = [_fake_lead(), _fake_lead()]
    session = _mock_session(rows)
    repo = LeadRepository(session)

    result_rows, next_cursor = await repo.list(workspace_id=ws_id, limit=1)

    assert len(result_rows) == 1
    assert next_cursor is not None
    value, pivot_id = _decode_cursor(next_cursor)
    last = rows[0]
    assert value == last.updated_at.isoformat()
    assert pivot_id == last.id


@pytest.mark.asyncio
async def test_sort_name_next_cursor_encodes_full_name(ws_id: uuid.UUID) -> None:
    rows = [_fake_lead(full_name="Alice Smith"), _fake_lead(full_name="Bob Jones")]
    session = _mock_session(rows)
    repo = LeadRepository(session)

    result_rows, next_cursor = await repo.list(workspace_id=ws_id, sort="name", limit=1)

    assert len(result_rows) == 1
    assert next_cursor is not None
    value, pivot_id = _decode_cursor(next_cursor)
    last = rows[0]
    assert value == last.full_name
    assert pivot_id == last.id


@pytest.mark.asyncio
async def test_sort_deal_potential_next_cursor_encodes_amount(ws_id: uuid.UUID) -> None:
    rows = [
        _fake_lead(deal_potential_cents=500_000),
        _fake_lead(deal_potential_cents=100_000),
    ]
    session = _mock_session(rows)
    repo = LeadRepository(session)

    result_rows, next_cursor = await repo.list(workspace_id=ws_id, sort="deal_potential", limit=1)

    assert len(result_rows) == 1
    assert next_cursor is not None
    value, pivot_id = _decode_cursor(next_cursor)
    last = rows[0]
    assert value == str(last.deal_potential_cents)
    assert pivot_id == last.id


@pytest.mark.asyncio
async def test_sort_deal_potential_next_cursor_treats_null_as_zero(ws_id: uuid.UUID) -> None:
    rows = [_fake_lead(deal_potential_cents=None), _fake_lead(deal_potential_cents=None)]
    session = _mock_session(rows)
    repo = LeadRepository(session)

    _, next_cursor = await repo.list(workspace_id=ws_id, sort="deal_potential", limit=1)

    assert next_cursor is not None
    value, _pivot_id = _decode_cursor(next_cursor)
    assert value == "0"


# ---------------------------------------------------------------------------
# No cursor when the result fits within the page (no trailing row)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_next_cursor_when_fewer_rows_than_limit(ws_id: uuid.UUID) -> None:
    rows = [_fake_lead()]
    session = _mock_session(rows)
    repo = LeadRepository(session)

    result_rows, next_cursor = await repo.list(workspace_id=ws_id, sort="deal_potential", limit=20)

    assert len(result_rows) == 1
    assert next_cursor is None
