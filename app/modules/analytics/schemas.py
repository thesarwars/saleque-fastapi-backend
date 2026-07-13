"""Pydantic schemas for the Analytics Overview API (EPIC-14, STORY-054, T7).

No database access — pure Pydantic models.

Metric clarifications (authoritative, per story spec):
- Deals Closed = WON deals only (pipeline_stages.win = true).
- Revenue is NOT FX-normalised; currency label comes from workspaces.currency.
- Conversion rate denominator = leads whose created_at falls in the chosen range;
  numerator = deals whose linked_lead_id points to one of those leads.
- KPI deltas compare the current period against the previous period of equal length.
"""

from __future__ import annotations

import datetime
import uuid
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# Date-range enum
# ---------------------------------------------------------------------------


class AnalyticsRange(StrEnum):
    """Valid date-range presets for the overview endpoint.

    ``custom`` requires explicit ``from`` and ``to`` query parameters.
    """

    seven_d = "7d"
    thirty_d = "30d"
    ninety_d = "90d"
    ytd = "ytd"
    year = "year"
    custom = "custom"


# ---------------------------------------------------------------------------
# KPI block
# ---------------------------------------------------------------------------


class KpiValue(BaseModel):
    """A single KPI figure with its delta against the prior equal-length period.

    ``delta`` is ``current - previous``; a positive delta is an improvement
    for revenue, deals_closed, new_leads, and conversion_rate.
    """

    model_config = ConfigDict(from_attributes=True)

    current: float
    previous: float
    delta: float


class RevenueKpi(BaseModel):
    """Revenue KPI — includes a currency label (from workspaces.currency).

    ``current`` and ``previous`` are in the workspace's native currency,
    stored as integer cents but exposed as floats here so the serialiser
    can pass raw cents without requiring a separate cents field.
    """

    model_config = ConfigDict(from_attributes=True)

    current: float
    previous: float
    delta: float
    # ISO-4217 currency code taken from workspaces.currency (e.g. "USD").
    currency: str


class KpisOut(BaseModel):
    """All four KPI blocks returned by the overview endpoint."""

    model_config = ConfigDict(from_attributes=True)

    # Total revenue from WON deals in the period (amount_cents summed, not FX-normalised).
    revenue: RevenueKpi
    # Count of WON deals (pipeline_stages.win = true) whose closed_at falls in the period.
    deals_closed: KpiValue
    # Count of leads whose created_at falls in the period.
    new_leads: KpiValue
    # Cohort conversion rate: (deals linked to a period lead) / (period leads) * 100.
    conversion_rate: KpiValue


# ---------------------------------------------------------------------------
# Revenue time series
# ---------------------------------------------------------------------------


class RevenueSeriesPoint(BaseModel):
    """A single (date, amount) data point in the revenue line chart."""

    model_config = ConfigDict(from_attributes=True)

    # ISO-8601 date string — the bucket label (day or week depending on range).
    date: str
    # Revenue in native currency cents for that bucket.
    amount_cents: int


class RevenueSeriesOut(BaseModel):
    """Ordered sequence of revenue time-series points."""

    model_config = ConfigDict(from_attributes=True)

    points: list[RevenueSeriesPoint] = Field(default_factory=list)
    # Currency code shared across all points.
    currency: str


# ---------------------------------------------------------------------------
# Leads by source
# ---------------------------------------------------------------------------


class LeadsBySourceItem(BaseModel):
    """Aggregate count of new leads grouped by acquisition source.

    Null source values are normalised to ``"Unknown"`` by the service layer.
    """

    model_config = ConfigDict(from_attributes=True)

    source: str  # "Unknown" when the leads.source column is NULL
    count: int


# ---------------------------------------------------------------------------
# Deals by stage
# ---------------------------------------------------------------------------


class DealsByStageItem(BaseModel):
    """Aggregate count of deals grouped by pipeline stage."""

    model_config = ConfigDict(from_attributes=True)

    stage_id: uuid.UUID
    label: str  # pipeline_stages.name
    count: int


# ---------------------------------------------------------------------------
# Recent activity (loosely typed — mirrors ActivityOut shape)
# ---------------------------------------------------------------------------


class AnalyticsActivityActor(BaseModel):
    """Lightweight actor embedded in a recent-activity entry."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    full_name: str | None = None
    email: str | None = None


class AnalyticsActivityItem(BaseModel):
    """A single recent-activity entry as returned by the overview endpoint.

    Field names intentionally mirror ``ActivityOut`` in the activity module
    so the service layer can reuse the same ORM rows; this is a separate
    schema to avoid a cross-module model import.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    actor_user_id: uuid.UUID | None = None
    actor: AnalyticsActivityActor | None = None
    parent_kind: str
    parent_id: uuid.UUID | None = None
    kind: str
    direction: str | None = None
    subject: str | None = None
    body: str | None = None
    payload: Any | None = None
    occurred_at: datetime.datetime
    created_at: datetime.datetime


# ---------------------------------------------------------------------------
# Top-level overview response
# ---------------------------------------------------------------------------


class AnalyticsOverviewOut(BaseModel):
    """Top-level response for GET /api/internal/analytics/overview.

    Field names are camelCase in the JSON contract (per the EPIC-14 spec):
      kpis, revenueSeries, leadsBySource, dealsByStage, recentActivity.

    Because the existing codebase does NOT use an alias_generator, these
    fields are defined with their camelCase names directly so that
    ``model_dump(by_alias=False)`` (the default) already produces the
    correct JSON keys expected by the frontend.
    """

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    # ISO-4217 currency code from workspaces.currency — repeated at the top
    # level for convenience (also present inside ``kpis.revenue``).
    currency: str

    # The four KPI figures with their prior-period deltas.
    kpis: KpisOut

    # Resolved [start, end) bounds of the selected range, in UTC. The KPI
    # drill-downs pass these to the list endpoints (deals won_from/won_to,
    # leads created_from/created_to) so the filtered list total equals the tile.
    periodStart: datetime.datetime  # noqa: N815
    periodEnd: datetime.datetime  # noqa: N815

    # Revenue over time — key matches EPIC-14 spec: "revenueSeries".
    revenueSeries: RevenueSeriesOut  # noqa: N815

    # Leads grouped by source — key matches EPIC-14 spec: "leadsBySource".
    leadsBySource: list[LeadsBySourceItem] = Field(default_factory=list)  # noqa: N815

    # Deals grouped by stage — key matches EPIC-14 spec: "dealsByStage".
    dealsByStage: list[DealsByStageItem] = Field(default_factory=list)  # noqa: N815

    # Recent activity feed — key matches EPIC-14 spec: "recentActivity".
    recentActivity: list[AnalyticsActivityItem] = Field(default_factory=list)  # noqa: N815
