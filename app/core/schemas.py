"""Core shared Pydantic schemas — EPIC-21, STORY-074 T3.

This module is the canonical home for ``AggregationSpec`` and its supporting
types (enums, result DTOs).  Placing them here keeps the dependency graph
clean:

    core ← any module   (allowed)
    report → core       (OK — report imports from here)
    deal/lead/task/activity → core   (OK — owning repos import from here)

Putting ``AggregationSpec`` in ``app.modules.report.schemas`` would invert
the graph (other modules would have to import from report), creating a cycle.

No database access — pure Pydantic / enum definitions.
"""

from __future__ import annotations

import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class ReportKind(StrEnum):
    """The top-level entity type that the report aggregates over.

    Each kind maps to a specific owning module and backing table:
      - deal      → modules/deal     → deals
      - lead      → modules/lead     → leads
      - task      → modules/task     → tasks
      - activity  → modules/activity → activities
    """

    deal = "deal"
    lead = "lead"
    task = "task"
    activity = "activity"


class Dimension(StrEnum):
    """Allowed GROUP-BY dimensions for report aggregation.

    Not every dimension is valid for every kind; the allowlist matrix in this
    module enforces valid combinations.

    Dimension semantics:
      - owner         group by the owner/assignee user (owner_user_id)
      - stage         group by pipeline stage (deals only)
      - status        group by record status (leads, tasks)
      - source        group by acquisition source (leads, deals)
      - date_period   group by a time bucket (day/week/month) anchored at created_at
      - priority      group by priority field (deals, tasks)
      - kind          group by activity kind (activities only)
    """

    owner = "owner"
    stage = "stage"
    status = "status"
    source = "source"
    date_period = "date_period"
    priority = "priority"
    kind = "kind"


class Measure(StrEnum):
    """Allowed aggregation measures.

    Not every measure is valid for every kind; the allowlist matrix enforces
    valid combinations.

    Measure semantics:
      - count           COUNT(*) — valid for all kinds
      - sum_amount      SUM(amount_cents) — deals only (have an amount field)
      - avg_amount      AVG(amount_cents) — deals only
      - avg_cycle_time  AVG(closed_at - created_at)  for deals (where closed_at not null)
                        AVG(completed_at - created_at) for tasks (where completed_at not null)
                        INVALID for lead and activity (no terminal timestamp)
    """

    count = "count"
    sum_amount = "sum_amount"
    avg_amount = "avg_amount"
    avg_cycle_time = "avg_cycle_time"


class PeriodBucket(StrEnum):
    """Time-bucket granularity used when the ``date_period`` dimension is selected.

    Weeks are ISO-8601 Monday-start; anchor column is ``created_at`` for all kinds.
    """

    day = "day"
    week = "week"
    month = "month"


# ---------------------------------------------------------------------------
# Allowlist matrix
# ---------------------------------------------------------------------------
# This matrix is the single source of truth for which (kind, dimension) and
# (kind, measure) combinations are permitted.  It lives here (core) because
# both the report compiler (app.modules.report.compiler) and any owning-module
# query layer need to reference and enforce it.
#
# Structure:
#   DIMENSION_ALLOWLIST[kind] = frozenset of allowed Dimension values
#   MEASURE_ALLOWLIST[kind]   = frozenset of allowed Measure values

DIMENSION_ALLOWLIST: dict[ReportKind, frozenset[Dimension]] = {
    ReportKind.deal: frozenset(
        {
            Dimension.owner,
            Dimension.stage,
            Dimension.source,
            Dimension.priority,
            Dimension.date_period,
        }
    ),
    ReportKind.lead: frozenset(
        {
            Dimension.owner,
            Dimension.status,
            Dimension.source,
            Dimension.date_period,
        }
    ),
    ReportKind.task: frozenset(
        {
            Dimension.owner,
            Dimension.status,
            Dimension.priority,
            Dimension.date_period,
        }
    ),
    ReportKind.activity: frozenset(
        {
            Dimension.owner,
            Dimension.kind,
            Dimension.date_period,
        }
    ),
}

MEASURE_ALLOWLIST: dict[ReportKind, frozenset[Measure]] = {
    ReportKind.deal: frozenset(
        {
            Measure.count,
            Measure.sum_amount,
            Measure.avg_amount,
            Measure.avg_cycle_time,
        }
    ),
    ReportKind.lead: frozenset(
        {
            Measure.count,
        }
    ),
    ReportKind.task: frozenset(
        {
            Measure.count,
            Measure.avg_cycle_time,
        }
    ),
    ReportKind.activity: frozenset(
        {
            Measure.count,
        }
    ),
}


# ---------------------------------------------------------------------------
# Validator function
# ---------------------------------------------------------------------------


def validate_agg_spec_combinations(
    kind: ReportKind,
    dimensions: list[Dimension],
    measures: list[Measure],
) -> list[str]:
    """Return a list of field-specific validation error messages.

    An empty list means the combination is fully valid.

    Encoded rules (authoritative, ratified in STORY-074 T3):

    1. avg_cycle_time is valid ONLY for ``deal`` and ``task``.
       - deal:  avg(closed_at  - created_at)  where closed_at  is not null.
       - task:  avg(completed_at - created_at) where completed_at is not null.
       - lead and activity have no terminal timestamp → rejected.

    2. sum_amount / avg_amount apply to ``deal`` only (amount_cents column).
       All other kinds lack an amount field → rejected.

    3. date_period dimension requires a PeriodBucket to be set on the spec
       (enforced at the AggregationSpec model level via a @model_validator).

    4. Any dimension or measure not present in the allowlist for the given kind
       is rejected with a message that names the field and the invalid value.

    This function is intentionally pure (no I/O) so it can be exercised in
    fast unit tests without a database.
    """
    errors: list[str] = []

    allowed_dims = DIMENSION_ALLOWLIST[kind]
    allowed_measures = MEASURE_ALLOWLIST[kind]

    # Validate dimensions
    for dim in dimensions:
        if dim not in allowed_dims:
            errors.append(
                f"dimensions: '{dim.value}' is not a valid dimension for kind "
                f"'{kind.value}'. Allowed dimensions: "
                f"{sorted(d.value for d in allowed_dims)}."
            )

    # Validate measures — with specific guidance for known-bad combos
    for measure in measures:
        if measure not in allowed_measures:
            if measure is Measure.avg_cycle_time:
                errors.append(
                    f"measures: 'avg_cycle_time' is not valid for kind '{kind.value}'. "
                    f"avg_cycle_time requires a terminal timestamp "
                    f"(closed_at for deals, completed_at for tasks); "
                    f"'{kind.value}' has no such field. Use kind 'deal' or 'task' instead."
                )
            elif measure in (Measure.sum_amount, Measure.avg_amount):
                errors.append(
                    f"measures: '{measure.value}' is not valid for kind '{kind.value}'. "
                    f"Amount measures (sum_amount, avg_amount) require an amount_cents "
                    f"column, which only 'deal' records have."
                )
            else:
                errors.append(
                    f"measures: '{measure.value}' is not a valid measure for kind "
                    f"'{kind.value}'. Allowed measures: "
                    f"{sorted(m.value for m in allowed_measures)}."
                )

    return errors


# ---------------------------------------------------------------------------
# Filter schema
# ---------------------------------------------------------------------------


class ReportFilter(BaseModel):
    """A single column-level filter clause applied before aggregation.

    This is deliberately simple: the compiler translates these into WHERE
    conditions; no arbitrary SQL is permitted.

    ``field``   — the column/attribute name to filter on (e.g. 'owner_user_id',
                  'stage_id', 'source', 'status').
    ``op``      — comparison operator: 'eq', 'neq', 'in', 'not_in'.
    ``value``   — the filter value.  For 'in'/'not_in', pass a list.
    """

    model_config = ConfigDict(from_attributes=True)

    field: str = Field(..., min_length=1, max_length=128)
    op: str = Field(default="eq", pattern=r"^(eq|neq|in|not_in)$")
    value: Any = None


# ---------------------------------------------------------------------------
# AggregationSpec — the canonical contract between report compiler and owning repos
# ---------------------------------------------------------------------------


class AggregationSpec(BaseModel):
    """Typed, validated spec that the report compiler produces and owning repos consume.

    The compiler in ``app.modules.report.compiler`` translates a saved report's
    DSL (stored as JSONB) into an ``AggregationSpec`` and passes it to the
    appropriate owning module's query layer (e.g. deal repository).

    Owning repos implement:
        async def aggregate(spec: AggregationSpec) -> tuple[list[AggRow], AggTotals]

    Workspace timezone is resolved at runtime by the caller; it is NOT stored
    in the spec because it is a workspace-level setting retrieved from the DB
    at request time.
    """

    model_config = ConfigDict(from_attributes=True)

    # Which entity type to aggregate over.
    kind: ReportKind

    # One or more GROUP BY axes.  At least one dimension is required.
    dimensions: list[Dimension] = Field(..., min_length=1)

    # One or more aggregate measures.  At least one measure is required.
    measures: list[Measure] = Field(..., min_length=1)

    # Optional WHERE filters applied before aggregation.
    filters: list[ReportFilter] = Field(default_factory=list)

    # Optional inclusive date range applied on created_at.
    date_from: datetime.date | None = None
    date_to: datetime.date | None = None

    # Required when ``date_period`` is included in dimensions.
    period_bucket: PeriodBucket | None = None

    # Workspace ID — the RLS boundary; owning repos use this to scope queries.
    workspace_id: str | None = None

    @model_validator(mode="after")
    def _validate_combinations(self) -> AggregationSpec:
        """Enforce allowlist + date_period/period_bucket co-requirement."""
        errors = validate_agg_spec_combinations(
            self.kind, self.dimensions, self.measures
        )

        # date_period dimension requires a period_bucket
        if Dimension.date_period in self.dimensions and self.period_bucket is None:
            errors.append(
                "period_bucket: must be set (day, week, or month) when "
                "'date_period' is included in dimensions."
            )

        if errors:
            raise ValueError(
                "Invalid AggregationSpec — " + " | ".join(errors)
            )

        return self


# ---------------------------------------------------------------------------
# Result DTOs — what owning repos return from aggregate()
# ---------------------------------------------------------------------------


class AggRow(BaseModel):
    """A single aggregated row returned by an owning repo's aggregate() call.

    ``dimension_values`` — mapping of dimension name → group key value.
      e.g. {"owner": "alice@example.com", "stage": "Proposal"}

    ``measure_values``   — mapping of measure name → computed value.
      e.g. {"count": 12, "sum_amount": 480000}
    """

    model_config = ConfigDict(from_attributes=True)

    dimension_values: dict[str, Any] = Field(default_factory=dict)
    measure_values: dict[str, Any] = Field(default_factory=dict)


class AggTotals(BaseModel):
    """Grand totals across all rows for each requested measure.

    Produced by the owning repo alongside the per-group rows.
    e.g. {"count": 45, "sum_amount": 2_400_000}
    """

    model_config = ConfigDict(from_attributes=True)

    totals: dict[str, Any] = Field(default_factory=dict)
