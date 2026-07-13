"""Unit tests for analytics schemas — schema round-trip + JSON-key contract.

No DB, no network. Uses uuid.uuid7() per project convention.

Test inventory
--------------
1. test_range_enum_values           — AnalyticsRange has all six expected values.
2. test_kpi_value_delta             — KpiValue serialises current/previous/delta.
3. test_revenue_kpi_carries_currency — RevenueKpi includes the currency label.
4. test_kpis_out_round_trip         — KpisOut → model_dump keys match contract.
5. test_revenue_series_round_trip   — RevenueSeriesOut → model_dump.
6. test_leads_by_source_unknown     — "Unknown" source round-trips correctly.
7. test_deals_by_stage_round_trip   — DealsByStageItem UUID and label survive.
8. test_recent_activity_round_trip  — AnalyticsActivityItem mirrors ActivityOut shape.
9. test_overview_json_keys          — AnalyticsOverviewOut produces the exact
                                      camelCase keys the EPIC-14 spec mandates.
10. test_overview_empty_lists       — Zero-valued / empty payload is valid.
"""

from __future__ import annotations

import datetime
import uuid

import pytest
from app.modules.analytics.schemas import (
    AnalyticsActivityActor,
    AnalyticsActivityItem,
    AnalyticsOverviewOut,
    AnalyticsRange,
    DealsByStageItem,
    KpisOut,
    KpiValue,
    LeadsBySourceItem,
    RevenueKpi,
    RevenueSeriesOut,
    RevenueSeriesPoint,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NOW = datetime.datetime(2026, 6, 23, 12, 0, 0, tzinfo=datetime.UTC)


def _kpi_value(current: float = 10.0, previous: float = 8.0) -> KpiValue:
    return KpiValue(current=current, previous=previous, delta=current - previous)


def _revenue_kpi(
    current: float = 100_000.0,
    previous: float = 80_000.0,
    currency: str = "USD",
) -> RevenueKpi:
    return RevenueKpi(
        current=current,
        previous=previous,
        delta=current - previous,
        currency=currency,
    )


def _kpis_out() -> KpisOut:
    return KpisOut(
        revenue=_revenue_kpi(),
        deals_closed=_kpi_value(5.0, 3.0),
        new_leads=_kpi_value(20.0, 15.0),
        conversion_rate=_kpi_value(25.0, 20.0),
    )


def _revenue_series() -> RevenueSeriesOut:
    return RevenueSeriesOut(
        points=[
            RevenueSeriesPoint(date="2026-06-16", amount_cents=50_000),
            RevenueSeriesPoint(date="2026-06-23", amount_cents=50_000),
        ],
        currency="USD",
    )


def _activity_item() -> AnalyticsActivityItem:
    actor = AnalyticsActivityActor(
        id=uuid.uuid7(),
        full_name="Jane Smith",
        email="jane@example.com",
    )
    return AnalyticsActivityItem(
        id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        actor_user_id=actor.id,
        actor=actor,
        parent_kind="deal",
        parent_id=uuid.uuid7(),
        kind="note",
        direction=None,
        subject="Follow-up",
        body="Called the prospect.",
        payload=None,
        occurred_at=_NOW,
        created_at=_NOW,
    )


def _overview() -> AnalyticsOverviewOut:
    return AnalyticsOverviewOut(
        currency="USD",
        kpis=_kpis_out(),
        periodStart=datetime.datetime(2026, 7, 1, tzinfo=datetime.timezone.utc),
        periodEnd=datetime.datetime(2026, 8, 1, tzinfo=datetime.timezone.utc),
        revenueSeries=_revenue_series(),
        leadsBySource=[LeadsBySourceItem(source="Website", count=12)],
        dealsByStage=[DealsByStageItem(stage_id=uuid.uuid7(), label="Proposal", count=3)],
        recentActivity=[_activity_item()],
    )


# ---------------------------------------------------------------------------
# 1. Range enum values
# ---------------------------------------------------------------------------


def test_range_enum_values() -> None:
    expected = {"7d", "30d", "90d", "ytd", "year", "custom"}
    assert {r.value for r in AnalyticsRange} == expected


def test_range_enum_members() -> None:
    assert AnalyticsRange("7d") is AnalyticsRange.seven_d
    assert AnalyticsRange("30d") is AnalyticsRange.thirty_d
    assert AnalyticsRange("90d") is AnalyticsRange.ninety_d
    assert AnalyticsRange("ytd") is AnalyticsRange.ytd
    assert AnalyticsRange("year") is AnalyticsRange.year
    assert AnalyticsRange("custom") is AnalyticsRange.custom


# ---------------------------------------------------------------------------
# 2. KpiValue
# ---------------------------------------------------------------------------


def test_kpi_value_delta() -> None:
    kpi = _kpi_value(10.0, 8.0)
    data = kpi.model_dump()
    assert data["current"] == 10.0
    assert data["previous"] == 8.0
    assert data["delta"] == pytest.approx(2.0)


def test_kpi_value_negative_delta() -> None:
    kpi = _kpi_value(5.0, 9.0)
    assert kpi.delta == pytest.approx(-4.0)


def test_kpi_value_zero_delta() -> None:
    kpi = _kpi_value(7.0, 7.0)
    assert kpi.delta == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 3. RevenueKpi carries currency
# ---------------------------------------------------------------------------


def test_revenue_kpi_carries_currency() -> None:
    kpi = _revenue_kpi(currency="EUR")
    data = kpi.model_dump()
    assert data["currency"] == "EUR"
    assert data["delta"] == pytest.approx(20_000.0)


# ---------------------------------------------------------------------------
# 4. KpisOut round-trip
# ---------------------------------------------------------------------------


def test_kpis_out_round_trip() -> None:
    kpis = _kpis_out()
    data = kpis.model_dump()
    assert set(data.keys()) == {"revenue", "deals_closed", "new_leads", "conversion_rate"}
    assert data["revenue"]["currency"] == "USD"
    assert data["deals_closed"]["current"] == 5.0
    assert data["new_leads"]["current"] == 20.0
    assert data["conversion_rate"]["current"] == 25.0


def test_kpis_out_reconstruct() -> None:
    """model_dump → reconstruct → model_dump produces identical output."""
    kpis = _kpis_out()
    data = kpis.model_dump()
    rebuilt = KpisOut.model_validate(data)
    assert rebuilt.model_dump() == data


# ---------------------------------------------------------------------------
# 5. RevenueSeriesOut round-trip
# ---------------------------------------------------------------------------


def test_revenue_series_round_trip() -> None:
    series = _revenue_series()
    data = series.model_dump()
    assert data["currency"] == "USD"
    assert len(data["points"]) == 2
    assert data["points"][0]["date"] == "2026-06-16"
    assert data["points"][0]["amount_cents"] == 50_000


# ---------------------------------------------------------------------------
# 6. LeadsBySourceItem — "Unknown" source
# ---------------------------------------------------------------------------


def test_leads_by_source_unknown() -> None:
    item = LeadsBySourceItem(source="Unknown", count=7)
    data = item.model_dump()
    assert data["source"] == "Unknown"
    assert data["count"] == 7


def test_leads_by_source_named() -> None:
    item = LeadsBySourceItem(source="Referral", count=4)
    assert item.source == "Referral"


# ---------------------------------------------------------------------------
# 7. DealsByStageItem
# ---------------------------------------------------------------------------


def test_deals_by_stage_round_trip() -> None:
    stage_id = uuid.uuid7()
    item = DealsByStageItem(stage_id=stage_id, label="Won", count=2)
    data = item.model_dump()
    assert data["stage_id"] == stage_id
    assert data["label"] == "Won"
    assert data["count"] == 2


# ---------------------------------------------------------------------------
# 8. AnalyticsActivityItem mirrors ActivityOut shape
# ---------------------------------------------------------------------------


def test_recent_activity_round_trip() -> None:
    item = _activity_item()
    data = item.model_dump()
    # Keys must mirror ActivityOut fields used by the frontend.
    assert "id" in data
    assert "workspace_id" in data
    assert "actor_user_id" in data
    assert "actor" in data
    assert data["actor"]["full_name"] == "Jane Smith"
    assert "parent_kind" in data
    assert "parent_id" in data
    assert "kind" in data
    assert "occurred_at" in data
    assert "created_at" in data


def test_recent_activity_actor_optional() -> None:
    """actor and actor_user_id are optional (system / inbound activities)."""
    item = AnalyticsActivityItem(
        id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        parent_kind="lead",
        kind="email",
        occurred_at=_NOW,
        created_at=_NOW,
    )
    data = item.model_dump()
    assert data["actor"] is None
    assert data["actor_user_id"] is None


# ---------------------------------------------------------------------------
# 9. AnalyticsOverviewOut — JSON key contract (THE CRITICAL TEST)
# ---------------------------------------------------------------------------


def test_overview_json_keys() -> None:
    """Top-level model_dump() must produce the exact camelCase keys the
    EPIC-14 spec mandates: kpis / revenueSeries / leadsBySource /
    dealsByStage / recentActivity / currency.
    """
    overview = _overview()
    data = overview.model_dump()

    required_keys = {
        "currency",
        "kpis",
        "periodStart",
        "periodEnd",
        "revenueSeries",
        "leadsBySource",
        "dealsByStage",
        "recentActivity",
    }
    assert required_keys == set(data.keys()), (
        f"Key mismatch. Got {set(data.keys())}, expected {required_keys}"
    )


def test_overview_currency_propagates() -> None:
    overview = _overview()
    data = overview.model_dump()
    assert data["currency"] == "USD"
    assert data["kpis"]["revenue"]["currency"] == "USD"
    assert data["revenueSeries"]["currency"] == "USD"


def test_overview_revenue_series_key() -> None:
    """revenueSeries must be a camelCase key, not revenue_series."""
    overview = _overview()
    data = overview.model_dump()
    assert "revenueSeries" in data
    assert "revenue_series" not in data


def test_overview_leads_by_source_key() -> None:
    """leadsBySource must be a camelCase key, not leads_by_source."""
    overview = _overview()
    data = overview.model_dump()
    assert "leadsBySource" in data
    assert "leads_by_source" not in data


def test_overview_deals_by_stage_key() -> None:
    """dealsByStage must be a camelCase key, not deals_by_stage."""
    overview = _overview()
    data = overview.model_dump()
    assert "dealsByStage" in data
    assert "deals_by_stage" not in data


def test_overview_recent_activity_key() -> None:
    """recentActivity must be a camelCase key, not recent_activity."""
    overview = _overview()
    data = overview.model_dump()
    assert "recentActivity" in data
    assert "recent_activity" not in data


def test_overview_round_trip() -> None:
    """model_dump → model_validate → model_dump is identity."""
    overview = _overview()
    data = overview.model_dump()
    rebuilt = AnalyticsOverviewOut.model_validate(data)
    assert rebuilt.model_dump() == data


# ---------------------------------------------------------------------------
# 10. Empty / zero-valued payload
# ---------------------------------------------------------------------------


def test_overview_empty_lists() -> None:
    """A zero-valued overview (empty workspace) must serialise without error."""
    zero_kpi = KpiValue(current=0.0, previous=0.0, delta=0.0)
    overview = AnalyticsOverviewOut(
        currency="USD",
        kpis=KpisOut(
            revenue=RevenueKpi(current=0.0, previous=0.0, delta=0.0, currency="USD"),
            deals_closed=zero_kpi,
            new_leads=zero_kpi,
            conversion_rate=zero_kpi,
        ),
        periodStart=datetime.datetime(2026, 7, 1, tzinfo=datetime.timezone.utc),
        periodEnd=datetime.datetime(2026, 8, 1, tzinfo=datetime.timezone.utc),
        revenueSeries=RevenueSeriesOut(points=[], currency="USD"),
        leadsBySource=[],
        dealsByStage=[],
        recentActivity=[],
    )
    data = overview.model_dump()
    assert data["kpis"]["revenue"]["current"] == 0.0
    assert data["leadsBySource"] == []
    assert data["dealsByStage"] == []
    assert data["recentActivity"] == []
    assert data["revenueSeries"]["points"] == []
