"""Unit tests for AnalyticsService orchestration (EPIC-14, STORY-054, T8).

All five downstream services are stubbed — no DB connection required.

Test inventory
--------------
 1. test_payload_shape_matches_schema       — output is a valid AnalyticsOverviewOut.
 2. test_conversion_rate_zero_division      — new_leads=0 → conversion_rate=0 (no ZDE).
 3. test_all_empty_returns_zero_payload     — all-empty workspace → all-zero / empty payload.
 4. test_kpi_deltas_current_vs_prior        — delta = current − prior for all KPIs.
 5. test_dst_boundary_utc_bounds_7d         — DST-crossing range passes correct UTC bounds.
 6. test_no_other_module_model_imports      — analytics/service.py imports no foreign models.py.
 7. test_no_direct_session_access           — service issues no direct SQL (no session.execute).
 8. test_lead_ids_in_period_empty_set       — lead.lead_ids_in_period → empty set → no ZDE.
 9. test_prior_period_equal_length          — prior period duration = current period duration.
10. test_custom_range_bounds                — custom range produces correct [from_, to+1d) window.
"""

from __future__ import annotations

import ast
import datetime
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.modules.analytics.schemas import (
    AnalyticsOverviewOut,
    AnalyticsRange,
    RevenueSeriesPoint,
)
from app.modules.analytics.service import (
    AnalyticsService,
    _conversion_rate,
    _granularity,
    _prior_bounds,
    _resolve_bounds,
)

_WS_ANALYTICS = uuid.uuid7()

# ---------------------------------------------------------------------------
# Shared UUIDs (all UUIDv7 per project convention)
# ---------------------------------------------------------------------------

WS_ID = uuid.uuid7()
ORG_ID = uuid.uuid7()
STAGE_ID = uuid.uuid7()
ACTOR_ID = uuid.uuid7()
ACTIVITY_ID = uuid.uuid7()


# ---------------------------------------------------------------------------
# Helper: build a list of stub revenue series points
# ---------------------------------------------------------------------------


def _make_revenue_points(
    num_points: int = 7,
    amount_cents: int = 0,
) -> list[SimpleNamespace]:
    """Return a list of duck-typed RevenuePoint stubs with bucket_start + amount_cents."""
    base = datetime.date(2026, 6, 17)
    return [
        SimpleNamespace(
            bucket_start=(base + datetime.timedelta(days=i)).isoformat(),
            amount_cents=amount_cents,
        )
        for i in range(num_points)
    ]


# ---------------------------------------------------------------------------
# Stub factories
# ---------------------------------------------------------------------------


def _make_activity_out(workspace_id: uuid.UUID = WS_ID) -> MagicMock:
    """Return a duck-typed ActivityOut stub."""
    a = MagicMock()
    a.id = uuid.uuid7()
    a.workspace_id = workspace_id
    a.actor_user_id = ACTOR_ID
    a.actor = MagicMock()
    a.actor.id = ACTOR_ID
    a.actor.full_name = "Test User"
    a.actor.email = "test@example.com"
    a.parent_kind = "deal"
    a.parent_id = uuid.uuid7()
    a.kind = "note"
    a.direction = None
    a.subject = "Hello"
    a.body = "Body text"
    a.payload = None
    a.occurred_at = datetime.datetime(2026, 6, 23, 10, 0, tzinfo=datetime.UTC)
    a.created_at = datetime.datetime(2026, 6, 23, 10, 0, tzinfo=datetime.UTC)
    return a


def _make_stage_mock(stage_id: uuid.UUID, name: str) -> MagicMock:
    stage = MagicMock()
    stage.id = stage_id
    stage.name = name
    stage.deleted_at = None
    return stage


def _make_pipeline_mock(stages: list[MagicMock]) -> MagicMock:
    pipeline = MagicMock()
    pipeline.id = uuid.uuid7()
    pipeline.stages = stages
    return pipeline


class _StageCount:
    """Local replica of deal.repository.StageCount for test stubs."""

    __slots__ = ("stage_id", "count")

    def __init__(self, stage_id: uuid.UUID, count: int) -> None:
        self.stage_id = stage_id
        self.count = count


# ---------------------------------------------------------------------------
# Fixture: mock session (never used by orchestrator beyond construction)
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    return session


# ---------------------------------------------------------------------------
# Fixture: build a fully-stubbed AnalyticsService with controllable sub-svc
# ---------------------------------------------------------------------------


def _make_svc(
    session: AsyncMock,
    *,
    timezone: str = "UTC",
    currency: str = "USD",
    win_ids: set[uuid.UUID] | None = None,
    cur_revenue: int = 10_000_00,
    prior_revenue: int = 8_000_00,
    cur_won: int = 5,
    prior_won: int = 3,
    cur_stage_counts: list[_StageCount] | None = None,
    cur_lead_ids: set[uuid.UUID] | None = None,
    prior_lead_ids: set[uuid.UUID] | None = None,
    cur_new_leads: int = 20,
    prior_new_leads: int = 15,
    cur_converted: int = 4,
    prior_converted: int = 3,
    cur_leads_by_source: list[tuple[str, int]] | None = None,
    recent_activities: list[Any] | None = None,
    pipelines: list[Any] | None = None,
    revenue_points: list[Any] | None = None,
) -> AnalyticsService:
    """Construct an AnalyticsService with all sub-services mocked."""
    if win_ids is None:
        win_ids = {uuid.uuid7()}
    if cur_stage_counts is None:
        cur_stage_counts = [_StageCount(STAGE_ID, 2)]
    if cur_lead_ids is None:
        cur_lead_ids = {uuid.uuid7(), uuid.uuid7()}
    if prior_lead_ids is None:
        prior_lead_ids = {uuid.uuid7()}
    if cur_leads_by_source is None:
        cur_leads_by_source = [("Website", 5), ("Unknown", 3)]
    if recent_activities is None:
        recent_activities = [_make_activity_out()]
    if pipelines is None:
        stage = _make_stage_mock(STAGE_ID, "Proposal")
        pipelines = [_make_pipeline_mock([stage])]
    if revenue_points is None:
        revenue_points = _make_revenue_points(7)

    # Stub WorkspaceService
    ws_svc = AsyncMock()
    ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=(timezone, currency))

    # Stub PipelineService
    pl_svc = AsyncMock()
    pl_svc.win_stage_ids = AsyncMock(return_value=win_ids)
    pl_svc.list = AsyncMock(return_value=pipelines)

    # Stub DealService
    deal_svc = AsyncMock()
    deal_svc.revenue_summary = AsyncMock(side_effect=[cur_revenue, prior_revenue])
    deal_svc.won_count = AsyncMock(side_effect=[cur_won, prior_won])
    # deals_by_stage is a snapshot (no period args) — see STORY-054
    deal_svc.deals_by_stage = AsyncMock(return_value=cur_stage_counts)
    deal_svc.converted_lead_count = AsyncMock(side_effect=[cur_converted, prior_converted])
    # revenue_series returns zero-filled or seeded points for the current period.
    deal_svc.revenue_series = AsyncMock(return_value=revenue_points)

    # Stub LeadService
    lead_svc = AsyncMock()
    lead_svc.lead_ids_in_period = AsyncMock(side_effect=[cur_lead_ids, prior_lead_ids])
    lead_svc.new_lead_count = AsyncMock(side_effect=[cur_new_leads, prior_new_leads])
    lead_svc.leads_by_source = AsyncMock(return_value=cur_leads_by_source)

    # Stub ActivityService
    act_svc = AsyncMock()
    act_svc.recent = AsyncMock(return_value=recent_activities)

    svc = AnalyticsService(session)

    with (
        patch("app.modules.analytics.service.WorkspaceService", return_value=ws_svc),
        patch("app.modules.analytics.service.PipelineService", return_value=pl_svc),
        patch("app.modules.analytics.service.DealService", return_value=deal_svc),
        patch("app.modules.analytics.service.LeadService", return_value=lead_svc),
        patch("app.modules.analytics.service.ActivityService", return_value=act_svc),
    ):
        svc._ws_svc_stub = ws_svc
        svc._pl_svc_stub = pl_svc
        svc._deal_svc_stub = deal_svc
        svc._lead_svc_stub = lead_svc
        svc._act_svc_stub = act_svc

    return svc


async def _call_overview(
    svc: AnalyticsService,
    *,
    range_: AnalyticsRange = AnalyticsRange.seven_d,
    from_: datetime.date | None = None,
    to: datetime.date | None = None,
    timezone: str = "UTC",
    currency: str = "USD",
    win_ids: set[uuid.UUID] | None = None,
    cur_revenue: int = 10_000_00,
    prior_revenue: int = 8_000_00,
    cur_won: int = 5,
    prior_won: int = 3,
    cur_stage_counts: list[_StageCount] | None = None,
    cur_lead_ids: set[uuid.UUID] | None = None,
    prior_lead_ids: set[uuid.UUID] | None = None,
    cur_new_leads: int = 20,
    prior_new_leads: int = 15,
    cur_converted: int = 4,
    prior_converted: int = 3,
    cur_leads_by_source: list[tuple[str, int]] | None = None,
    recent_activities: list[Any] | None = None,
    pipelines: list[Any] | None = None,
    revenue_points: list[Any] | None = None,
) -> AnalyticsOverviewOut:
    """Helper: patch sub-services and call overview()."""
    if win_ids is None:
        win_ids = {uuid.uuid7()}
    if cur_stage_counts is None:
        cur_stage_counts = [_StageCount(STAGE_ID, 2)]
    if cur_lead_ids is None:
        cur_lead_ids = {uuid.uuid7(), uuid.uuid7()}
    if prior_lead_ids is None:
        prior_lead_ids = {uuid.uuid7()}
    if cur_leads_by_source is None:
        cur_leads_by_source = [("Website", 5)]
    if recent_activities is None:
        recent_activities = [_make_activity_out()]
    if pipelines is None:
        stage = _make_stage_mock(STAGE_ID, "Proposal")
        pipelines = [_make_pipeline_mock([stage])]
    if revenue_points is None:
        revenue_points = _make_revenue_points(7)

    ws_svc = AsyncMock()
    ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=(timezone, currency))

    pl_svc = AsyncMock()
    pl_svc.win_stage_ids = AsyncMock(return_value=win_ids)
    pl_svc.list = AsyncMock(return_value=pipelines)

    deal_svc = AsyncMock()
    deal_svc.revenue_summary = AsyncMock(side_effect=[cur_revenue, prior_revenue])
    deal_svc.won_count = AsyncMock(side_effect=[cur_won, prior_won])
    # deals_by_stage is a snapshot (no period args) — see STORY-054
    deal_svc.deals_by_stage = AsyncMock(return_value=cur_stage_counts)
    deal_svc.converted_lead_count = AsyncMock(side_effect=[cur_converted, prior_converted])
    # revenue_series: zero-filled by default (7 daily buckets)
    deal_svc.revenue_series = AsyncMock(return_value=revenue_points)

    lead_svc = AsyncMock()
    lead_svc.lead_ids_in_period = AsyncMock(side_effect=[cur_lead_ids, prior_lead_ids])
    lead_svc.new_lead_count = AsyncMock(side_effect=[cur_new_leads, prior_new_leads])
    lead_svc.leads_by_source = AsyncMock(return_value=cur_leads_by_source)

    act_svc = AsyncMock()
    act_svc.recent = AsyncMock(return_value=recent_activities)

    with (
        patch("app.modules.analytics.service.WorkspaceService", return_value=ws_svc),
        patch("app.modules.analytics.service.PipelineService", return_value=pl_svc),
        patch("app.modules.analytics.service.DealService", return_value=deal_svc),
        patch("app.modules.analytics.service.LeadService", return_value=lead_svc),
        patch("app.modules.analytics.service.ActivityService", return_value=act_svc),
    ):
        result = await svc.overview(WS_ID, range_, from_=from_, to=to)

    return result


# ===========================================================================
# 1. Payload shape matches AnalyticsOverviewOut
# ===========================================================================


@pytest.mark.asyncio
async def test_payload_shape_matches_schema(mock_session: AsyncMock) -> None:
    svc = AnalyticsService(mock_session)
    result = await _call_overview(svc)

    assert isinstance(result, AnalyticsOverviewOut)
    data = result.model_dump()
    required_top_keys = {
        "currency",
        "kpis",
        "periodStart",
        "periodEnd",
        "revenueSeries",
        "leadsBySource",
        "dealsByStage",
        "recentActivity",
    }
    assert set(data.keys()) == required_top_keys

    assert "revenue" in data["kpis"]
    assert "deals_closed" in data["kpis"]
    assert "new_leads" in data["kpis"]
    assert "conversion_rate" in data["kpis"]

    # Revenue KPI has currency label
    assert "currency" in data["kpis"]["revenue"]

    # revenueSeries has a non-empty points list (implemented — no longer deferred)
    assert "points" in data["revenueSeries"]
    assert len(data["revenueSeries"]["points"]) > 0, (
        "revenueSeries.points must be non-empty (STORY-054 T9 implemented)"
    )
    first_point = data["revenueSeries"]["points"][0]
    assert "date" in first_point
    assert "amount_cents" in first_point

    # Leads by source items have source + count
    assert len(data["leadsBySource"]) > 0
    assert "source" in data["leadsBySource"][0]
    assert "count" in data["leadsBySource"][0]

    # Deals by stage items have stage_id + label + count
    assert len(data["dealsByStage"]) > 0
    first_stage = data["dealsByStage"][0]
    assert "stage_id" in first_stage
    assert "label" in first_stage
    assert "count" in first_stage

    # Recent activity items mirror ActivityOut shape
    assert len(data["recentActivity"]) > 0
    first_act = data["recentActivity"][0]
    for field in ("id", "workspace_id", "parent_kind", "kind", "occurred_at", "created_at"):
        assert field in first_act, f"Missing field {field!r} in recentActivity item"


# ===========================================================================
# 2. Conversion rate ÷0 guard
# ===========================================================================


@pytest.mark.asyncio
async def test_conversion_rate_zero_division(mock_session: AsyncMock) -> None:
    """When new_leads = 0 for both periods, conversion_rate must be 0 (not ZDE)."""
    svc = AnalyticsService(mock_session)
    result = await _call_overview(
        svc,
        cur_new_leads=0,
        prior_new_leads=0,
        cur_converted=0,
        prior_converted=0,
        cur_lead_ids=set(),
        prior_lead_ids=set(),
    )
    assert result.kpis.conversion_rate.current == pytest.approx(0.0)
    assert result.kpis.conversion_rate.previous == pytest.approx(0.0)
    assert result.kpis.conversion_rate.delta == pytest.approx(0.0)


def test_conversion_rate_helper_zero() -> None:
    assert _conversion_rate(0, 0) == pytest.approx(0.0)


def test_conversion_rate_helper_normal() -> None:
    # 4 out of 20 leads converted → 20%
    assert _conversion_rate(4, 20) == pytest.approx(20.0)


# ===========================================================================
# 3. All-empty workspace returns all-zero payload (not an error)
# ===========================================================================


@pytest.mark.asyncio
async def test_all_empty_returns_zero_payload(mock_session: AsyncMock) -> None:
    """Empty workspace: all counts zero, lists empty — no exception raised."""
    svc = AnalyticsService(mock_session)
    result = await _call_overview(
        svc,
        win_ids=set(),
        cur_revenue=0,
        prior_revenue=0,
        cur_won=0,
        prior_won=0,
        cur_stage_counts=[],
        cur_lead_ids=set(),
        prior_lead_ids=set(),
        cur_new_leads=0,
        prior_new_leads=0,
        cur_converted=0,
        prior_converted=0,
        cur_leads_by_source=[],
        recent_activities=[],
        pipelines=[],
    )
    data = result.model_dump()
    assert data["kpis"]["revenue"]["current"] == pytest.approx(0.0)
    assert data["kpis"]["deals_closed"]["current"] == pytest.approx(0.0)
    assert data["kpis"]["new_leads"]["current"] == pytest.approx(0.0)
    assert data["kpis"]["conversion_rate"]["current"] == pytest.approx(0.0)
    assert data["leadsBySource"] == []
    assert data["dealsByStage"] == []
    assert data["recentActivity"] == []


# ===========================================================================
# 4. KPI deltas: current − prior
# ===========================================================================


@pytest.mark.asyncio
async def test_kpi_deltas_current_vs_prior(mock_session: AsyncMock) -> None:
    svc = AnalyticsService(mock_session)
    result = await _call_overview(
        svc,
        cur_revenue=100_000,
        prior_revenue=80_000,
        cur_won=10,
        prior_won=6,
        cur_new_leads=30,
        prior_new_leads=20,
        cur_converted=6,  # 6/30 = 20%
        prior_converted=4,  # 4/20 = 20%
    )
    assert result.kpis.revenue.delta == pytest.approx(100_000 - 80_000)
    assert result.kpis.deals_closed.delta == pytest.approx(10 - 6)
    assert result.kpis.new_leads.delta == pytest.approx(30 - 20)

    expected_cur_conv = (6 / 30) * 100
    expected_prior_conv = (4 / 20) * 100
    assert result.kpis.conversion_rate.current == pytest.approx(expected_cur_conv)
    assert result.kpis.conversion_rate.previous == pytest.approx(expected_prior_conv)
    assert result.kpis.conversion_rate.delta == pytest.approx(
        expected_cur_conv - expected_prior_conv
    )


# ===========================================================================
# 5. DST-boundary range: correct UTC bounds passed to sub-services
# ===========================================================================


def test_dst_boundary_utc_bounds_7d() -> None:
    """7d range crossing a DST transition produces correct UTC period bounds.

    America/New_York springs forward on the second Sunday of March 2027
    (2027-03-14 02:00 → 03:00).  We pick a 7-day window that straddles
    that night: today_local = 2027-03-17 (EST→EDT transition at 03-14).

    start_date = today − 6 days = 2027-03-11
    end_date   = today + 1 day  = 2027-03-18

    Before DST (2027-03-11 00:00 EST) → UTC = 05:00
    After DST  (2027-03-18 00:00 EDT) → UTC = 04:00

    So period_start is 05:00 UTC and period_end is 04:00 UTC the next day.
    """
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("America/New_York")
    today_local = datetime.date(2027, 3, 17)

    cur_start, cur_end = _resolve_bounds(AnalyticsRange.seven_d, None, None, today_local, tz)

    # 2027-03-11 00:00 EST = 2027-03-11 05:00 UTC
    expected_start = datetime.datetime(2027, 3, 11, 5, 0, 0, tzinfo=datetime.UTC)
    # 2027-03-18 00:00 EDT = 2027-03-18 04:00 UTC
    expected_end = datetime.datetime(2027, 3, 18, 4, 0, 0, tzinfo=datetime.UTC)

    assert cur_start == expected_start, (
        f"DST start mismatch: got {cur_start!r}, expected {expected_start!r}"
    )
    assert cur_end == expected_end, f"DST end mismatch: got {cur_end!r}, expected {expected_end!r}"


# ===========================================================================
# 6. Guard: analytics/service.py imports NO other-module models
# ===========================================================================


def test_no_other_module_model_imports() -> None:
    """Parse analytics/service.py AST and assert it has no 'from app.modules.X.models'
    or 'import app.modules.X.models' statements (except analytics itself).

    This enforces the cross-module rule: the orchestrator may import services
    and schemas from other modules, but NEVER their models.
    """
    service_path = (
        Path(__file__).parent.parent.parent.parent.parent
        / "app"
        / "modules"
        / "analytics"
        / "service.py"
    )
    source = service_path.read_text()
    tree = ast.parse(source)

    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and "app.modules." in node.module:
                parts = node.module.split(".")
                # Structure: app.modules.<module_name>.<sub>; allow analytics own schemas
                if len(parts) >= 4 and parts[3] == "models" and parts[2] != "analytics":
                    violations.append(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if (
                    "app.modules." in alias.name
                    and ".models" in alias.name
                    and "analytics.models" not in alias.name
                ):
                    violations.append(alias.name)

    assert violations == [], f"analytics/service.py imports foreign module models: {violations}"


# ===========================================================================
# 7. Guard: orchestrator issues no direct session.execute / session.add calls
# ===========================================================================


@pytest.mark.asyncio
async def test_no_direct_session_access(mock_session: AsyncMock) -> None:
    """The analytics service must not call session.execute/add/flush directly.

    We pass a real AsyncMock session and assert that none of its DB-access
    methods were called after overview() returns (all DB calls happen inside
    sub-service stubs, not in the orchestrator itself).
    """
    svc = AnalyticsService(mock_session)
    await _call_overview(svc)

    # The orchestrator must not have touched these session methods directly.
    mock_session.execute.assert_not_called()
    mock_session.add.assert_not_called()
    mock_session.flush.assert_not_called()
    mock_session.commit.assert_not_called()


# ===========================================================================
# 8. lead_ids_in_period → empty set → no ZDE in converted_lead_count
# ===========================================================================


@pytest.mark.asyncio
async def test_lead_ids_in_period_empty_set(mock_session: AsyncMock) -> None:
    """When lead_ids_in_period returns empty set, conversion rate is 0, not error."""
    svc = AnalyticsService(mock_session)
    result = await _call_overview(
        svc,
        cur_lead_ids=set(),
        prior_lead_ids=set(),
        cur_new_leads=0,
        prior_new_leads=0,
        cur_converted=0,
        prior_converted=0,
    )
    # Just verify no exception and the values are 0
    assert result.kpis.conversion_rate.current == pytest.approx(0.0)
    assert result.kpis.conversion_rate.previous == pytest.approx(0.0)


# ===========================================================================
# 9. Prior period has equal duration to current period
# ===========================================================================


def test_prior_period_equal_length() -> None:
    """Prior period duration must equal current period duration for all presets."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    today_local = datetime.date(2026, 6, 23)

    for range_ in (
        AnalyticsRange.seven_d,
        AnalyticsRange.thirty_d,
        AnalyticsRange.ninety_d,
        AnalyticsRange.ytd,
        AnalyticsRange.year,
    ):
        cur_start, cur_end = _resolve_bounds(range_, None, None, today_local, tz)
        prior_start, prior_end = _prior_bounds(cur_start, cur_end)

        cur_duration = cur_end - cur_start
        prior_duration = prior_end - prior_start

        assert cur_duration == prior_duration, (
            f"Range {range_}: prior duration {prior_duration} != current {cur_duration}"
        )
        # Prior ends where current starts
        assert prior_end == cur_start


# ===========================================================================
# 10. Custom range: correct [from_, to+1d) UTC window
# ===========================================================================


def test_custom_range_bounds() -> None:
    """Custom range [from_, to] produces UTC bounds [midnight(from_), midnight(to+1)]."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    from_ = datetime.date(2026, 6, 1)
    to = datetime.date(2026, 6, 15)

    today_local = datetime.date(2026, 6, 23)  # irrelevant for custom
    cur_start, cur_end = _resolve_bounds(AnalyticsRange.custom, from_, to, today_local, tz)

    expected_start = datetime.datetime(2026, 6, 1, 0, 0, 0, tzinfo=datetime.UTC)
    expected_end = datetime.datetime(2026, 6, 16, 0, 0, 0, tzinfo=datetime.UTC)  # to+1d

    assert cur_start == expected_start
    assert cur_end == expected_end

    # Duration = 15 days exactly
    assert (cur_end - cur_start).days == 15


# ===========================================================================
# Bonus: unit test for lead.service.lead_ids_in_period (delegates to repo)
# ===========================================================================


@pytest.mark.asyncio
async def test_lead_service_lead_ids_in_period_delegates() -> None:
    """LeadService.lead_ids_in_period delegates to repository.ids_in_period."""
    from app.modules.lead.service import LeadService

    mock_sess = AsyncMock()
    svc = LeadService(mock_sess)

    expected_ids = {uuid.uuid7(), uuid.uuid7()}
    svc._repo.ids_in_period = AsyncMock(return_value=expected_ids)

    period_start = datetime.datetime(2026, 6, 1, 0, 0, tzinfo=datetime.UTC)
    period_end = datetime.datetime(2026, 6, 16, 0, 0, tzinfo=datetime.UTC)

    result = await svc.lead_ids_in_period(period_start, period_end, workspace_id=_WS_ANALYTICS)

    assert result == expected_ids
    svc._repo.ids_in_period.assert_awaited_once_with(period_start, period_end, workspace_id=_WS_ANALYTICS)


@pytest.mark.asyncio
async def test_lead_service_lead_ids_in_period_empty() -> None:
    """LeadService.lead_ids_in_period returns empty set when no leads exist."""
    from app.modules.lead.service import LeadService

    mock_sess = AsyncMock()
    svc = LeadService(mock_sess)
    svc._repo.ids_in_period = AsyncMock(return_value=set())

    period_start = datetime.datetime(2026, 6, 1, 0, 0, tzinfo=datetime.UTC)
    period_end = datetime.datetime(2026, 6, 16, 0, 0, tzinfo=datetime.UTC)

    result = await svc.lead_ids_in_period(period_start, period_end, workspace_id=_WS_ANALYTICS)
    assert result == set()


# ===========================================================================
# Bonus: _resolve_bounds semantic tests
# ===========================================================================


def test_resolve_bounds_7d_correct_window() -> None:
    """7d: window covers exactly 7 days (today-6 through end-of-today)."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    today = datetime.date(2026, 6, 23)
    start, end = _resolve_bounds(AnalyticsRange.seven_d, None, None, today, tz)
    assert (end - start).days == 7


def test_resolve_bounds_30d_correct_window() -> None:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    today = datetime.date(2026, 6, 23)
    start, end = _resolve_bounds(AnalyticsRange.thirty_d, None, None, today, tz)
    assert (end - start).days == 30


def test_resolve_bounds_90d_correct_window() -> None:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    today = datetime.date(2026, 6, 23)
    start, end = _resolve_bounds(AnalyticsRange.ninety_d, None, None, today, tz)
    assert (end - start).days == 90


def test_resolve_bounds_ytd_starts_jan1() -> None:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    today = datetime.date(2026, 6, 23)
    start, end = _resolve_bounds(AnalyticsRange.ytd, None, None, today, tz)
    assert start == datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)


def test_resolve_bounds_year_full_calendar_year() -> None:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    today = datetime.date(2026, 6, 23)
    start, end = _resolve_bounds(AnalyticsRange.year, None, None, today, tz)
    assert start == datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
    assert end == datetime.datetime(2027, 1, 1, 0, 0, tzinfo=datetime.UTC)


def test_resolve_bounds_custom_missing_params_raises() -> None:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    today = datetime.date(2026, 6, 23)
    with pytest.raises(ValueError, match="from_ and to are required"):
        _resolve_bounds(AnalyticsRange.custom, None, None, today, tz)


# ===========================================================================
# 11. Granularity helper: daily vs monthly
# ===========================================================================


def test_granularity_7d_is_daily() -> None:
    """7-day range (≤ 90 days) → daily bucketing."""
    start = datetime.datetime(2026, 6, 17, 0, 0, tzinfo=datetime.UTC)
    end = datetime.datetime(2026, 6, 24, 0, 0, tzinfo=datetime.UTC)
    assert _granularity(start, end) == "daily"


def test_granularity_30d_is_daily() -> None:
    """30-day range (≤ 90 days) → daily bucketing."""
    start = datetime.datetime(2026, 5, 24, 0, 0, tzinfo=datetime.UTC)
    end = datetime.datetime(2026, 6, 23, 0, 0, tzinfo=datetime.UTC)
    assert _granularity(start, end) == "daily"


def test_granularity_90d_is_daily() -> None:
    """90-day range (exactly at threshold) → daily bucketing."""
    start = datetime.datetime(2026, 3, 25, 0, 0, tzinfo=datetime.UTC)
    end = datetime.datetime(2026, 6, 23, 0, 0, tzinfo=datetime.UTC)
    assert _granularity(start, end) == "daily"


def test_granularity_ytd_is_monthly() -> None:
    """YTD range (> 90 days for mid-year) → monthly bucketing."""
    # Jan 1 to Jun 23 = 173 days
    start = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
    end = datetime.datetime(2026, 6, 23, 0, 0, tzinfo=datetime.UTC)
    assert _granularity(start, end) == "monthly"


def test_granularity_full_year_is_monthly() -> None:
    """Full calendar year (365 days) → monthly bucketing."""
    start = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
    end = datetime.datetime(2027, 1, 1, 0, 0, tzinfo=datetime.UTC)
    assert _granularity(start, end) == "monthly"


# ===========================================================================
# 12. revenueSeries: non-trivially populated in overview() output
# ===========================================================================


@pytest.mark.asyncio
async def test_revenue_series_non_empty_in_overview(mock_session: AsyncMock) -> None:
    """overview() returns a non-empty revenueSeries.points list (T9 implemented).

    The stub returns 7 daily points; the orchestrator must assemble them into
    RevenueSeriesPoint objects and populate revenueSeries correctly.
    """
    svc = AnalyticsService(mock_session)
    result = await _call_overview(
        svc,
        range_=AnalyticsRange.seven_d,
        revenue_points=_make_revenue_points(7, amount_cents=0),
    )
    assert len(result.revenueSeries.points) == 7
    # All zero (stub returns zero-filled)
    assert all(p.amount_cents == 0 for p in result.revenueSeries.points)
    # Each point has a date string and amount_cents
    for pt in result.revenueSeries.points:
        assert isinstance(pt, RevenueSeriesPoint)
        assert isinstance(pt.date, str)
        assert isinstance(pt.amount_cents, int)


@pytest.mark.asyncio
async def test_revenue_series_with_revenue_in_overview(mock_session: AsyncMock) -> None:
    """overview() propagates non-zero amount_cents from deal_svc.revenue_series."""
    svc = AnalyticsService(mock_session)

    # Build 7 points where day 3 has revenue
    pts = _make_revenue_points(7, amount_cents=0)
    pts[3].amount_cents = 50_000  # $500 on the 4th bucket

    result = await _call_overview(
        svc,
        range_=AnalyticsRange.seven_d,
        revenue_points=pts,
    )
    assert result.revenueSeries.points[3].amount_cents == 50_000
    assert result.revenueSeries.currency == "USD"


@pytest.mark.asyncio
async def test_revenue_series_currency_matches_workspace(mock_session: AsyncMock) -> None:
    """revenueSeries.currency matches the workspace currency, not hardcoded."""
    svc = AnalyticsService(mock_session)
    result = await _call_overview(
        svc,
        currency="EUR",
        revenue_points=_make_revenue_points(7),
    )
    assert result.revenueSeries.currency == "EUR"


@pytest.mark.asyncio
async def test_revenue_series_empty_when_no_win_stages(mock_session: AsyncMock) -> None:
    """When win_ids is empty the orchestrator calls revenue_series with empty frozenset.

    deal_svc.revenue_series is still called (orchestrator does not short-circuit);
    the stub returns zero-filled points.
    """
    svc = AnalyticsService(mock_session)

    zero_pts = _make_revenue_points(7, amount_cents=0)
    result = await _call_overview(
        svc,
        win_ids=set(),
        cur_revenue=0,
        prior_revenue=0,
        cur_won=0,
        prior_won=0,
        revenue_points=zero_pts,
    )
    # Shape must be valid
    assert isinstance(result.revenueSeries.points, list)
    assert all(p.amount_cents == 0 for p in result.revenueSeries.points)


@pytest.mark.asyncio
async def test_revenue_series_monthly_range_in_overview(mock_session: AsyncMock) -> None:
    """YTD range triggers monthly granularity; stub returns 6 monthly points."""
    from types import SimpleNamespace

    svc = AnalyticsService(mock_session)

    monthly_pts = [
        SimpleNamespace(bucket_start=f"2026-{m:02d}-01", amount_cents=1000 * m)
        for m in range(1, 7)
    ]

    result = await _call_overview(
        svc,
        range_=AnalyticsRange.ytd,
        revenue_points=monthly_pts,
    )
    assert len(result.revenueSeries.points) == 6
    assert result.revenueSeries.points[0].date == "2026-01-01"
    assert result.revenueSeries.points[-1].date == "2026-06-01"
