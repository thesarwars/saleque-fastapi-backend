"""Pydantic schemas for the Report CRUD API — EPIC-21, STORY-074.

These are the JSON DSL request/response schemas exposed by the report module's
API endpoints.  They are separate from the aggregation infrastructure so that
the API layer can evolve independently of the query layer.

Binding constraint
------------------
``AggregationSpec`` and its enums / result DTOs live in ``app.core.schemas``,
NOT here.  Importing them from ``app.core`` is the correct direction:

    report ← core   (allowed — core is always upstream)

Placing ``AggregationSpec`` in this file would force deal/lead/task/activity
modules to import from ``app.modules.report``, inverting the dependency graph.

No database access — pure Pydantic models.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.schemas import (  # noqa: F401 — re-exported for API layer use
    AggregationSpec,
    AggRow,
    AggTotals,
    Dimension,
    Measure,
    PeriodBucket,
    ReportFilter,
    ReportKind,
)

# ---------------------------------------------------------------------------
# Report visibility
# ---------------------------------------------------------------------------


class ReportVisibility(str):
    """Valid visibility values for a saved report."""

    PRIVATE = "private"
    WORKSPACE = "workspace"


# ---------------------------------------------------------------------------
# Report definition DSL  (the JSONB payload stored in reports.definition)
# ---------------------------------------------------------------------------


class ReportDefinition(BaseModel):
    """The DSL that defines what a report aggregates.

    This is the JSON structure stored in the ``reports.definition`` JSONB column
    and accepted by the API's create/update endpoints.  The API layer passes it
    to the compiler which converts it into an ``AggregationSpec``.

    All enum fields are validated by Pydantic against the imported enums from
    ``app.core.schemas``; invalid values produce a 422 response automatically.
    """

    model_config = ConfigDict(from_attributes=True)

    # Which entity kind to aggregate over.
    kind: ReportKind

    # One or more GROUP BY dimensions (at least one required).
    dimensions: list[Dimension] = Field(..., min_length=1)

    # One or more aggregate measures (at least one required).
    measures: list[Measure] = Field(..., min_length=1)

    # Optional WHERE filters applied before aggregation.
    filters: list[ReportFilter] = Field(default_factory=list)

    # Inclusive date range applied on created_at.  Both optional — when both
    # omitted the query is unbounded in time.
    date_from: datetime.date | None = None
    date_to: datetime.date | None = None

    # Required when ``date_period`` is included in dimensions.
    period_bucket: PeriodBucket | None = None


# ---------------------------------------------------------------------------
# Report CRUD DTOs
# ---------------------------------------------------------------------------


class ReportCreate(BaseModel):
    """Request body for POST /api/internal/reports.

    ``name`` is optional.  When omitted, ``null``, or blank (whitespace
    only), the service layer auto-generates a human-readable name server
    side via ``app.modules.report.naming.build_report_name`` — see
    ``ReportService.create_report``.  When provided, it is used verbatim
    (stripped) by the service layer.
    """

    model_config = ConfigDict(from_attributes=True)

    name: str | None = Field(default=None, max_length=256)
    definition: ReportDefinition
    visibility: str = Field(default="private", pattern=r"^(private|workspace)$")


class ReportUpdate(BaseModel):
    """Request body for PATCH /api/internal/reports/{id}."""

    model_config = ConfigDict(from_attributes=True)

    name: str | None = Field(default=None, min_length=1, max_length=256)
    definition: ReportDefinition | None = None
    visibility: str | None = Field(default=None, pattern=r"^(private|workspace)$")


class ReportOut(BaseModel):
    """Response body for report CRUD endpoints."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    owner_user_id: uuid.UUID
    name: str
    definition: dict[str, Any]  # raw JSONB as returned from ORM
    visibility: str
    created_at: datetime.datetime
    updated_at: datetime.datetime


class ReportListOut(BaseModel):
    """Response for GET /api/internal/reports (paginated list)."""

    model_config = ConfigDict(from_attributes=True)

    items: list[ReportOut] = Field(default_factory=list)
    total: int = 0


# ---------------------------------------------------------------------------
# Run response DTOs
# ---------------------------------------------------------------------------


class ReportRunOut(BaseModel):
    """Response body for POST /api/internal/reports/{id}/run.

    ``rows``    — per-group aggregated rows (AggRow list from owning repo).
    ``totals``  — grand totals across all rows (AggTotals from owning repo).
    ``chart_config`` — optional hint dict for the frontend chart renderer;
                       populated by the compiler / service layer.
    """

    model_config = ConfigDict(from_attributes=True)

    rows: list[AggRow] = Field(default_factory=list)
    totals: AggTotals = Field(default_factory=AggTotals)
    chart_config: dict[str, Any] = Field(default_factory=dict)
