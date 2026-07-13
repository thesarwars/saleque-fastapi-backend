"""Unit tests for LeadService aggregation methods (EPIC-14 / STORY-054, T4).

Tests verify:
- new_lead_count  delegates to repo.count_new and returns the int.
- leads_by_source delegates to repo.count_by_source and returns the list.
- Empty-range scenarios return 0 / [].
- NULL source bucketed as "Unknown" in leads_by_source.
- Caller can pass current-period and prior-period bounds independently.

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import datetime
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.modules.lead.repository import LeadRepository
from app.modules.lead.service import LeadService

_WS_ANALYTICS = uuid.uuid7()

# ---------------------------------------------------------------------------
# Fixed UTC bounds used across tests
# ---------------------------------------------------------------------------

_NOW = datetime.datetime(2026, 6, 1, 0, 0, 0, tzinfo=datetime.UTC)
_THIRTY_DAYS = datetime.timedelta(days=30)

# Current period: [May 2 00:00 … Jun 1 00:00)
_CUR_START = _NOW - _THIRTY_DAYS
_CUR_END = _NOW

# Prior period: [Apr 2 00:00 … May 2 00:00)
_PRIOR_START = _CUR_START - _THIRTY_DAYS
_PRIOR_END = _CUR_START


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_service(*, count_new: int = 0, by_source: list | None = None) -> LeadService:
    """Build a LeadService whose repository methods are mocked."""
    session = AsyncMock()
    svc = LeadService(session)
    repo_mock = MagicMock(spec=LeadRepository)
    repo_mock.count_new = AsyncMock(return_value=count_new)
    repo_mock.count_by_source = AsyncMock(return_value=by_source or [])
    svc._repo = repo_mock
    return svc


# ---------------------------------------------------------------------------
# new_lead_count
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_lead_count_returns_integer() -> None:
    svc = _make_service(count_new=7)
    result = await svc.new_lead_count(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)
    assert result == 7


@pytest.mark.asyncio
async def test_new_lead_count_empty_range_returns_zero() -> None:
    # When period_start == period_end no rows should match; repo returns 0.
    svc = _make_service(count_new=0)
    result = await svc.new_lead_count(_NOW, _NOW, workspace_id=_WS_ANALYTICS)
    assert result == 0


@pytest.mark.asyncio
async def test_new_lead_count_passes_bounds_to_repo() -> None:
    svc = _make_service(count_new=3)
    await svc.new_lead_count(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)
    svc._repo.count_new.assert_awaited_once_with(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_new_lead_count_current_vs_prior_period() -> None:
    """Caller can call new_lead_count twice with different bounds (current/prior)."""
    session = AsyncMock()
    svc = LeadService(session)
    repo_mock = MagicMock(spec=LeadRepository)

    async def _count_new_side_effect(
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        *,
        workspace_id: uuid.UUID,
    ) -> int:
        if period_start == _CUR_START:
            return 10
        if period_start == _PRIOR_START:
            return 4
        return 0

    repo_mock.count_new = AsyncMock(side_effect=_count_new_side_effect)
    svc._repo = repo_mock

    current = await svc.new_lead_count(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)
    prior = await svc.new_lead_count(_PRIOR_START, _PRIOR_END, workspace_id=_WS_ANALYTICS)

    assert current == 10
    assert prior == 4


# ---------------------------------------------------------------------------
# leads_by_source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_leads_by_source_empty_range_returns_empty_list() -> None:
    svc = _make_service(by_source=[])
    result = await svc.leads_by_source(_NOW, _NOW, workspace_id=_WS_ANALYTICS)
    assert result == []


@pytest.mark.asyncio
async def test_leads_by_source_returns_all_buckets() -> None:
    buckets = [("Website", 5), ("Referral", 3), ("LinkedIn", 1)]
    svc = _make_service(by_source=buckets)
    result = await svc.leads_by_source(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)
    assert result == buckets


@pytest.mark.asyncio
async def test_leads_by_source_null_source_bucketed_as_unknown() -> None:
    """The repo normalises NULL → 'Unknown'; service must surface that label."""
    buckets = [("Unknown", 8), ("Website", 2)]
    svc = _make_service(by_source=buckets)
    result = await svc.leads_by_source(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)
    labels = [label for label, _ in result]
    assert "Unknown" in labels
    # "Unknown" bucket must have count 8
    unknown_count = next(cnt for lbl, cnt in result if lbl == "Unknown")
    assert unknown_count == 8


@pytest.mark.asyncio
async def test_leads_by_source_passes_bounds_to_repo() -> None:
    svc = _make_service(by_source=[])
    await svc.leads_by_source(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)
    svc._repo.count_by_source.assert_awaited_once_with(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_leads_by_source_current_vs_prior_period() -> None:
    """Caller can invoke leads_by_source twice for current/prior comparison."""
    session = AsyncMock()
    svc = LeadService(session)
    repo_mock = MagicMock(spec=LeadRepository)

    async def _by_source_side_effect(
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        *,
        workspace_id: uuid.UUID,
    ) -> list[tuple[str, int]]:
        if period_start == _CUR_START:
            return [("Website", 6), ("Unknown", 2)]
        if period_start == _PRIOR_START:
            return [("Unknown", 5), ("Referral", 1)]
        return []

    repo_mock.count_by_source = AsyncMock(side_effect=_by_source_side_effect)
    svc._repo = repo_mock

    current = await svc.leads_by_source(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)
    prior = await svc.leads_by_source(_PRIOR_START, _PRIOR_END, workspace_id=_WS_ANALYTICS)

    assert current == [("Website", 6), ("Unknown", 2)]
    assert prior == [("Unknown", 5), ("Referral", 1)]


@pytest.mark.asyncio
async def test_leads_by_source_only_unknown_when_all_null() -> None:
    """When every lead in the period has source=NULL only the Unknown bucket appears."""
    svc = _make_service(by_source=[("Unknown", 15)])
    result = await svc.leads_by_source(_CUR_START, _CUR_END, workspace_id=_WS_ANALYTICS)
    assert len(result) == 1
    assert result[0] == ("Unknown", 15)


# ---------------------------------------------------------------------------
# uuid.uuid7() used in any fixture ids per project rule
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_uuid7_ids_in_fixture_context() -> None:
    """Sanity check: uuid.uuid7() is available and version-7 in tests."""
    generated = uuid.uuid7()
    assert generated.version == 7
