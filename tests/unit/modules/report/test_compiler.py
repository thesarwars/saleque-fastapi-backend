"""Unit tests for the report DSL compiler — EPIC-21, STORY-074 T5.

Tests cover:
  1.  Valid deal DSL → correct AggregationSpec (all fields forwarded).
  2.  Valid lead DSL with date range → spec has date_from / date_to.
  3.  Valid task DSL with period_bucket → spec has period_bucket.
  4.  Valid activity DSL → spec kind is activity.
  5.  Filters forwarded verbatim from definition → spec.
  6.  workspace_id NOT set by compiler (left None, service sets it).
  7.  Invalid combo (avg_cycle_time on lead) → pydantic.ValidationError.
  8.  Invalid combo (sum_amount on task) → pydantic.ValidationError with message.
  9.  Invalid combo (stage dimension on lead) → ValidationError mentioning 'stage'.
  10. date_period without period_bucket → ValidationError mentioning 'period_bucket'.
  11. Multiple invalid combos → ValidationError with multiple messages.
  12. Compiler is pure: compile_definition has no session/DB dependency.

No DB, no network — fast unit tests.
"""

from __future__ import annotations

import datetime

import pytest
from app.core.schemas import (
    AggregationSpec,
    Dimension,
    Measure,
    PeriodBucket,
    ReportFilter,
    ReportKind,
)
from app.modules.report.compiler import compile_definition
from app.modules.report.schemas import ReportDefinition
from pydantic import ValidationError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TODAY = datetime.date(2026, 6, 29)


def _defn(
    kind: ReportKind = ReportKind.deal,
    dimensions: list[Dimension] | None = None,
    measures: list[Measure] | None = None,
    *,
    filters: list[ReportFilter] | None = None,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
    period_bucket: PeriodBucket | None = None,
) -> ReportDefinition:
    """Construct a ReportDefinition with sensible defaults."""
    return ReportDefinition(
        kind=kind,
        dimensions=dimensions or [Dimension.owner],
        measures=measures or [Measure.count],
        filters=filters or [],
        date_from=date_from,
        date_to=date_to,
        period_bucket=period_bucket,
    )


# ===========================================================================
# 1. Valid deal DSL → correct AggregationSpec
# ===========================================================================


def test_compile_deal_owner_count() -> None:
    """compile_definition forwards kind, dimensions, measures to AggregationSpec."""
    defn = _defn(
        kind=ReportKind.deal,
        dimensions=[Dimension.owner],
        measures=[Measure.count],
    )
    spec = compile_definition(defn)

    assert isinstance(spec, AggregationSpec)
    assert spec.kind is ReportKind.deal
    assert spec.dimensions == [Dimension.owner]
    assert spec.measures == [Measure.count]


def test_compile_deal_stage_sum_amount() -> None:
    defn = _defn(
        kind=ReportKind.deal,
        dimensions=[Dimension.stage],
        measures=[Measure.sum_amount, Measure.count],
    )
    spec = compile_definition(defn)

    assert spec.kind is ReportKind.deal
    assert Dimension.stage in spec.dimensions
    assert Measure.sum_amount in spec.measures
    assert Measure.count in spec.measures


def test_compile_deal_avg_cycle_time() -> None:
    """avg_cycle_time is valid for deal; compiler must not reject it."""
    defn = _defn(
        kind=ReportKind.deal,
        dimensions=[Dimension.owner],
        measures=[Measure.avg_cycle_time],
    )
    spec = compile_definition(defn)
    assert Measure.avg_cycle_time in spec.measures


def test_compile_deal_multi_dimension() -> None:
    """Multiple valid dimensions produce a spec with all of them."""
    defn = _defn(
        kind=ReportKind.deal,
        dimensions=[Dimension.owner, Dimension.stage],
        measures=[Measure.count, Measure.avg_amount],
    )
    spec = compile_definition(defn)
    assert Dimension.owner in spec.dimensions
    assert Dimension.stage in spec.dimensions


# ===========================================================================
# 2. Valid lead DSL with date range → spec preserves date_from / date_to
# ===========================================================================


def test_compile_lead_with_date_range() -> None:
    defn = _defn(
        kind=ReportKind.lead,
        dimensions=[Dimension.source],
        measures=[Measure.count],
        date_from=datetime.date(2026, 1, 1),
        date_to=datetime.date(2026, 6, 30),
    )
    spec = compile_definition(defn)

    assert spec.date_from == datetime.date(2026, 1, 1)
    assert spec.date_to == datetime.date(2026, 6, 30)


def test_compile_no_date_range_leaves_none() -> None:
    defn = _defn(kind=ReportKind.lead)
    spec = compile_definition(defn)
    assert spec.date_from is None
    assert spec.date_to is None


# ===========================================================================
# 3. Valid task DSL with period_bucket → spec has period_bucket
# ===========================================================================


def test_compile_task_with_period_bucket() -> None:
    defn = _defn(
        kind=ReportKind.task,
        dimensions=[Dimension.date_period],
        measures=[Measure.count],
        period_bucket=PeriodBucket.month,
    )
    spec = compile_definition(defn)

    assert Dimension.date_period in spec.dimensions
    assert spec.period_bucket is PeriodBucket.month


def test_compile_deal_date_period_week_bucket() -> None:
    defn = _defn(
        kind=ReportKind.deal,
        dimensions=[Dimension.date_period],
        measures=[Measure.count],
        period_bucket=PeriodBucket.week,
    )
    spec = compile_definition(defn)
    assert spec.period_bucket is PeriodBucket.week


def test_compile_period_bucket_none_when_not_date_period() -> None:
    """When date_period is not in dimensions, period_bucket stays None."""
    defn = _defn(kind=ReportKind.deal)  # defaults to owner+count, no date_period
    spec = compile_definition(defn)
    assert spec.period_bucket is None


# ===========================================================================
# 4. Valid activity DSL → correct kind
# ===========================================================================


def test_compile_activity_kind_count() -> None:
    defn = _defn(
        kind=ReportKind.activity,
        dimensions=[Dimension.kind],
        measures=[Measure.count],
    )
    spec = compile_definition(defn)
    assert spec.kind is ReportKind.activity
    assert Dimension.kind in spec.dimensions


def test_compile_activity_owner_count() -> None:
    defn = _defn(
        kind=ReportKind.activity,
        dimensions=[Dimension.owner],
        measures=[Measure.count],
    )
    spec = compile_definition(defn)
    assert spec.kind is ReportKind.activity


# ===========================================================================
# 5. Filters forwarded verbatim
# ===========================================================================


def test_compile_filters_forwarded() -> None:
    """Filters in the definition are forwarded unchanged into the spec."""
    filters = [
        ReportFilter(field="source", op="eq", value="referral"),
        ReportFilter(field="owner_user_id", op="in", value=["uid1", "uid2"]),
    ]
    defn = _defn(
        kind=ReportKind.deal,
        filters=filters,
    )
    spec = compile_definition(defn)

    assert len(spec.filters) == 2
    assert spec.filters[0].field == "source"
    assert spec.filters[0].op == "eq"
    assert spec.filters[0].value == "referral"
    assert spec.filters[1].field == "owner_user_id"
    assert spec.filters[1].op == "in"


def test_compile_empty_filters_forwarded() -> None:
    defn = _defn(kind=ReportKind.lead, filters=[])
    spec = compile_definition(defn)
    assert spec.filters == []


# ===========================================================================
# 6. workspace_id is NOT set by the compiler (service stamps it)
# ===========================================================================


def test_compile_workspace_id_is_none() -> None:
    """compile_definition must NOT set workspace_id — the service does that."""
    defn = _defn(kind=ReportKind.deal)
    spec = compile_definition(defn)
    assert spec.workspace_id is None


# ===========================================================================
# 7. Invalid combo: avg_cycle_time on lead → ValidationError
# ===========================================================================


def test_compile_avg_cycle_time_on_lead_raises() -> None:
    """avg_cycle_time is invalid for lead; compiler surfaces ValidationError."""
    defn = ReportDefinition(
        kind=ReportKind.lead,
        dimensions=[Dimension.owner],
        measures=[Measure.avg_cycle_time],  # invalid for lead
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    assert "avg_cycle_time" in str(exc_info.value)


def test_compile_avg_cycle_time_on_activity_raises() -> None:
    defn = ReportDefinition(
        kind=ReportKind.activity,
        dimensions=[Dimension.owner],
        measures=[Measure.avg_cycle_time],
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    assert "avg_cycle_time" in str(exc_info.value)


# ===========================================================================
# 8. Invalid combo: sum_amount on task → ValidationError with message
# ===========================================================================


def test_compile_sum_amount_on_task_raises() -> None:
    defn = ReportDefinition(
        kind=ReportKind.task,
        dimensions=[Dimension.owner],
        measures=[Measure.sum_amount],
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    err_str = str(exc_info.value)
    assert "sum_amount" in err_str


def test_compile_sum_amount_on_lead_raises() -> None:
    defn = ReportDefinition(
        kind=ReportKind.lead,
        dimensions=[Dimension.owner],
        measures=[Measure.sum_amount],
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    assert "sum_amount" in str(exc_info.value)


def test_compile_avg_amount_on_task_raises() -> None:
    defn = ReportDefinition(
        kind=ReportKind.task,
        dimensions=[Dimension.owner],
        measures=[Measure.avg_amount],
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    assert "avg_amount" in str(exc_info.value)


# ===========================================================================
# 9. Invalid combo: stage dimension on lead → ValidationError mentioning 'stage'
# ===========================================================================


def test_compile_stage_dimension_on_lead_raises() -> None:
    defn = ReportDefinition(
        kind=ReportKind.lead,
        dimensions=[Dimension.stage],
        measures=[Measure.count],
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    assert "stage" in str(exc_info.value)


def test_compile_kind_dimension_on_deal_raises() -> None:
    defn = ReportDefinition(
        kind=ReportKind.deal,
        dimensions=[Dimension.kind],
        measures=[Measure.count],
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    err = str(exc_info.value)
    assert "kind" in err.lower()


def test_compile_status_dimension_on_deal_raises() -> None:
    defn = ReportDefinition(
        kind=ReportKind.deal,
        dimensions=[Dimension.status],
        measures=[Measure.count],
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    assert "status" in str(exc_info.value)


# ===========================================================================
# 10. date_period without period_bucket → ValidationError mentioning 'period_bucket'
# ===========================================================================


def test_compile_date_period_without_bucket_raises() -> None:
    """date_period dimension requires period_bucket; compiler must reject its absence."""
    defn = ReportDefinition(
        kind=ReportKind.deal,
        dimensions=[Dimension.date_period],
        measures=[Measure.count],
        period_bucket=None,  # intentionally missing
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    assert "period_bucket" in str(exc_info.value)


# ===========================================================================
# 11. Multiple invalid combos → ValidationError with multiple messages
# ===========================================================================


def test_compile_multiple_invalid_measures_raises() -> None:
    """Two invalid measures yield a ValidationError containing both names."""
    defn = ReportDefinition(
        kind=ReportKind.lead,
        dimensions=[Dimension.owner],
        measures=[Measure.avg_cycle_time, Measure.sum_amount],
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    err = str(exc_info.value)
    assert "avg_cycle_time" in err
    assert "sum_amount" in err


def test_compile_invalid_dim_and_measure_raises() -> None:
    """Invalid dimension + invalid measure both appear in the ValidationError."""
    defn = ReportDefinition(
        kind=ReportKind.activity,
        dimensions=[Dimension.stage],        # invalid for activity
        measures=[Measure.avg_cycle_time],   # invalid for activity
    )
    with pytest.raises(ValidationError) as exc_info:
        compile_definition(defn)
    err = str(exc_info.value)
    assert "stage" in err
    assert "avg_cycle_time" in err


# ===========================================================================
# 12. Compiler is pure: no session / DB side-effect
# ===========================================================================


def test_compile_requires_no_session() -> None:
    """compile_definition must complete synchronously with no I/O."""
    import inspect

    defn = _defn(kind=ReportKind.deal)
    # The function must be a regular (non-async) callable
    assert not inspect.iscoroutinefunction(compile_definition)
    # And it must return a spec without any network call
    spec = compile_definition(defn)
    assert isinstance(spec, AggregationSpec)
