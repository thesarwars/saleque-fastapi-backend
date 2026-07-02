"""Unit tests for the Report DSL schemas + allowlist validator — EPIC-21, STORY-074 T3.

Tests cover:
  1. Enum membership for ReportKind, Dimension, Measure, PeriodBucket.
  2. validate_agg_spec_combinations() — valid combos pass (empty error list).
  3. validate_agg_spec_combinations() — each invalid combo raises a clear,
     field-specific error message:
       a. avg_cycle_time on lead → rejected
       b. avg_cycle_time on activity → rejected
       c. sum_amount on lead → rejected
       d. avg_amount on task → rejected
       e. sum_amount on activity → rejected
       f. avg_amount on activity → rejected
       g. stage dimension on lead → rejected
       h. kind dimension on deal → rejected
       i. stage dimension on task → rejected
       j. status dimension on deal → rejected
  4. AggregationSpec model validator — valid specs construct without error.
  5. AggregationSpec model validator — date_period without period_bucket rejected.
  6. AggregationSpec model validator — invalid combos raise via model_validator.
  7. AggRow and AggTotals round-trip.
  8. ReportDefinition DSL schemas in report/schemas.py round-trip.
  9. ReportCreate / ReportUpdate / ReportOut CRUD DTOs.
 10. ReportRunOut response DTO.

No DB, no network. Uses uuid.uuid7() per project convention.
"""

from __future__ import annotations

import datetime
import uuid

import pytest
from app.core.schemas import (
    AggregationSpec,
    AggRow,
    AggTotals,
    Dimension,
    Measure,
    PeriodBucket,
    ReportFilter,
    ReportKind,
    validate_agg_spec_combinations,
)
from app.modules.report.schemas import (
    ReportCreate,
    ReportDefinition,
    ReportListOut,
    ReportOut,
    ReportRunOut,
    ReportUpdate,
)
from pydantic import ValidationError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NOW = datetime.datetime(2026, 6, 29, 12, 0, 0, tzinfo=datetime.UTC)
_TODAY = datetime.date(2026, 6, 29)


def _make_report_out(
    workspace_id: uuid.UUID | None = None,
    owner_user_id: uuid.UUID | None = None,
) -> ReportOut:
    return ReportOut(
        id=uuid.uuid7(),
        workspace_id=workspace_id or uuid.uuid7(),
        owner_user_id=owner_user_id or uuid.uuid7(),
        name="My Report",
        definition={"kind": "deal", "dimensions": ["owner"], "measures": ["count"]},
        visibility="private",
        created_at=_NOW,
        updated_at=_NOW,
    )


# ===========================================================================
# 1. Enum membership
# ===========================================================================


class TestEnumMembership:
    def test_report_kind_members(self) -> None:
        assert {k.value for k in ReportKind} == {"deal", "lead", "task", "activity"}

    def test_dimension_members(self) -> None:
        expected = {"owner", "stage", "status", "source", "date_period", "priority", "kind"}
        assert {d.value for d in Dimension} == expected

    def test_measure_members(self) -> None:
        expected = {"count", "sum_amount", "avg_amount", "avg_cycle_time"}
        assert {m.value for m in Measure} == expected

    def test_period_bucket_members(self) -> None:
        assert {p.value for p in PeriodBucket} == {"day", "week", "month"}

    def test_report_kind_enum_lookup(self) -> None:
        assert ReportKind("deal") is ReportKind.deal
        assert ReportKind("lead") is ReportKind.lead
        assert ReportKind("task") is ReportKind.task
        assert ReportKind("activity") is ReportKind.activity

    def test_measure_enum_lookup(self) -> None:
        assert Measure("count") is Measure.count
        assert Measure("sum_amount") is Measure.sum_amount
        assert Measure("avg_amount") is Measure.avg_amount
        assert Measure("avg_cycle_time") is Measure.avg_cycle_time

    def test_period_bucket_enum_lookup(self) -> None:
        assert PeriodBucket("day") is PeriodBucket.day
        assert PeriodBucket("week") is PeriodBucket.week
        assert PeriodBucket("month") is PeriodBucket.month


# ===========================================================================
# 2. validate_agg_spec_combinations — valid combos return empty error list
# ===========================================================================


class TestValidatorValidCombos:
    def test_deal_owner_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.deal, [Dimension.owner], [Measure.count]
        )
        assert errors == []

    def test_deal_stage_sum_amount(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.deal,
            [Dimension.stage],
            [Measure.sum_amount, Measure.count],
        )
        assert errors == []

    def test_deal_owner_avg_cycle_time(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.deal, [Dimension.owner], [Measure.avg_cycle_time]
        )
        assert errors == []

    def test_deal_date_period_avg_amount(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.deal,
            [Dimension.date_period],
            [Measure.avg_amount],
        )
        assert errors == []

    def test_deal_source_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.deal, [Dimension.source], [Measure.count]
        )
        assert errors == []

    def test_lead_owner_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.owner], [Measure.count]
        )
        assert errors == []

    def test_lead_status_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.status], [Measure.count]
        )
        assert errors == []

    def test_lead_source_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.source], [Measure.count]
        )
        assert errors == []

    def test_lead_date_period_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.date_period], [Measure.count]
        )
        assert errors == []

    def test_task_owner_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.task, [Dimension.owner], [Measure.count]
        )
        assert errors == []

    def test_task_owner_avg_cycle_time(self) -> None:
        """avg_cycle_time is valid for task (completed_at - created_at)."""
        errors = validate_agg_spec_combinations(
            ReportKind.task, [Dimension.owner], [Measure.avg_cycle_time]
        )
        assert errors == []

    def test_task_status_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.task, [Dimension.status], [Measure.count]
        )
        assert errors == []

    def test_task_priority_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.task, [Dimension.priority], [Measure.count]
        )
        assert errors == []

    def test_activity_owner_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.activity, [Dimension.owner], [Measure.count]
        )
        assert errors == []

    def test_activity_kind_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.activity, [Dimension.kind], [Measure.count]
        )
        assert errors == []

    def test_activity_date_period_count(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.activity, [Dimension.date_period], [Measure.count]
        )
        assert errors == []

    def test_multiple_valid_dimensions(self) -> None:
        """Multiple valid dimensions for deal."""
        errors = validate_agg_spec_combinations(
            ReportKind.deal,
            [Dimension.owner, Dimension.stage],
            [Measure.count, Measure.sum_amount],
        )
        assert errors == []

    def test_multiple_valid_dimensions_lead(self) -> None:
        """Multiple valid dimensions for lead."""
        errors = validate_agg_spec_combinations(
            ReportKind.lead,
            [Dimension.owner, Dimension.source],
            [Measure.count],
        )
        assert errors == []


# ===========================================================================
# 3. validate_agg_spec_combinations — invalid combos produce field-specific errors
# ===========================================================================


class TestValidatorInvalidCombos:
    # ---- avg_cycle_time on lead -----------------------------------------

    def test_avg_cycle_time_on_lead_rejected(self) -> None:
        """avg_cycle_time MUST be rejected for lead with a clear message."""
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.owner], [Measure.avg_cycle_time]
        )
        assert len(errors) == 1
        assert "avg_cycle_time" in errors[0]
        assert "lead" in errors[0]
        assert "measures:" in errors[0]

    def test_avg_cycle_time_on_lead_message_mentions_terminal_timestamp(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.owner], [Measure.avg_cycle_time]
        )
        # The message should explain WHY it is invalid
        assert "closed_at" in errors[0] or "completed_at" in errors[0] or "terminal" in errors[0]

    # ---- avg_cycle_time on activity ------------------------------------

    def test_avg_cycle_time_on_activity_rejected(self) -> None:
        """avg_cycle_time MUST be rejected for activity with a clear message."""
        errors = validate_agg_spec_combinations(
            ReportKind.activity, [Dimension.owner], [Measure.avg_cycle_time]
        )
        assert len(errors) == 1
        assert "avg_cycle_time" in errors[0]
        assert "activity" in errors[0]
        assert "measures:" in errors[0]

    def test_avg_cycle_time_on_activity_message_mentions_terminal_timestamp(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.activity, [Dimension.owner], [Measure.avg_cycle_time]
        )
        assert "closed_at" in errors[0] or "completed_at" in errors[0] or "terminal" in errors[0]

    # ---- sum_amount on non-deal kinds ----------------------------------

    def test_sum_amount_on_lead_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.owner], [Measure.sum_amount]
        )
        assert len(errors) == 1
        assert "sum_amount" in errors[0]
        assert "lead" in errors[0]
        assert "measures:" in errors[0]

    def test_sum_amount_on_task_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.task, [Dimension.owner], [Measure.sum_amount]
        )
        assert len(errors) == 1
        assert "sum_amount" in errors[0]
        assert "measures:" in errors[0]
        assert "amount_cents" in errors[0] or "amount" in errors[0]

    def test_sum_amount_on_activity_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.activity, [Dimension.owner], [Measure.sum_amount]
        )
        assert len(errors) == 1
        assert "sum_amount" in errors[0]
        assert "measures:" in errors[0]

    # ---- avg_amount on non-deal kinds ----------------------------------

    def test_avg_amount_on_lead_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.owner], [Measure.avg_amount]
        )
        assert len(errors) == 1
        assert "avg_amount" in errors[0]
        assert "measures:" in errors[0]

    def test_avg_amount_on_task_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.task, [Dimension.owner], [Measure.avg_amount]
        )
        assert len(errors) == 1
        assert "avg_amount" in errors[0]
        assert "measures:" in errors[0]

    def test_avg_amount_on_activity_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.activity, [Dimension.owner], [Measure.avg_amount]
        )
        assert len(errors) == 1
        assert "avg_amount" in errors[0]
        assert "measures:" in errors[0]

    # ---- Invalid dimensions for specific kinds -------------------------

    def test_stage_dimension_on_lead_rejected(self) -> None:
        """'stage' is a deal-only dimension; should be rejected for lead."""
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.stage], [Measure.count]
        )
        assert len(errors) == 1
        assert "stage" in errors[0]
        assert "lead" in errors[0]
        assert "dimensions:" in errors[0]

    def test_stage_dimension_on_task_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.task, [Dimension.stage], [Measure.count]
        )
        assert len(errors) == 1
        assert "stage" in errors[0]
        assert "dimensions:" in errors[0]

    def test_stage_dimension_on_activity_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.activity, [Dimension.stage], [Measure.count]
        )
        assert len(errors) == 1
        assert "stage" in errors[0]
        assert "dimensions:" in errors[0]

    def test_kind_dimension_on_deal_rejected(self) -> None:
        """'kind' is an activity-only dimension."""
        errors = validate_agg_spec_combinations(
            ReportKind.deal, [Dimension.kind], [Measure.count]
        )
        assert len(errors) == 1
        assert "kind" in errors[0]
        assert "deal" in errors[0]
        assert "dimensions:" in errors[0]

    def test_status_dimension_on_deal_rejected(self) -> None:
        """'status' is valid for lead/task; not for deal."""
        errors = validate_agg_spec_combinations(
            ReportKind.deal, [Dimension.status], [Measure.count]
        )
        assert len(errors) == 1
        assert "status" in errors[0]
        assert "deal" in errors[0]
        assert "dimensions:" in errors[0]

    def test_kind_dimension_on_task_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.task, [Dimension.kind], [Measure.count]
        )
        assert len(errors) == 1
        assert "dimensions:" in errors[0]

    def test_kind_dimension_on_lead_rejected(self) -> None:
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.kind], [Measure.count]
        )
        assert len(errors) == 1
        assert "dimensions:" in errors[0]

    # ---- Multiple errors returned for multiple violations ---------------

    def test_multiple_violations_accumulate(self) -> None:
        """Two invalid measures should yield two error messages."""
        errors = validate_agg_spec_combinations(
            ReportKind.lead,
            [Dimension.owner],
            [Measure.avg_cycle_time, Measure.sum_amount],
        )
        assert len(errors) == 2
        messages = " ".join(errors)
        assert "avg_cycle_time" in messages
        assert "sum_amount" in messages

    def test_dimension_and_measure_both_invalid(self) -> None:
        """Invalid dimension + invalid measure yields two separate errors."""
        errors = validate_agg_spec_combinations(
            ReportKind.activity,
            [Dimension.stage],        # invalid for activity
            [Measure.avg_cycle_time], # invalid for activity
        )
        assert len(errors) == 2
        # One error mentions dimensions, the other measures
        dim_errors = [e for e in errors if "dimensions:" in e]
        measure_errors = [e for e in errors if "measures:" in e]
        assert len(dim_errors) == 1
        assert len(measure_errors) == 1

    def test_error_message_mentions_field_prefix(self) -> None:
        """Each error starts with 'dimensions:' or 'measures:' field prefix."""
        dim_err = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.stage], [Measure.count]
        )
        assert dim_err[0].startswith("dimensions:")

        meas_err = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.owner], [Measure.sum_amount]
        )
        assert meas_err[0].startswith("measures:")

    def test_error_message_lists_allowed_dimensions(self) -> None:
        """Error for an invalid dimension lists the allowed dimensions."""
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.stage], [Measure.count]
        )
        # Should mention what IS allowed
        assert "owner" in errors[0] or "Allowed" in errors[0]

    def test_error_message_lists_allowed_measures(self) -> None:
        """Error for a generic invalid measure lists the allowed measures."""
        # Use a kind where count is the only measure; pick an invalid one.
        errors = validate_agg_spec_combinations(
            ReportKind.lead, [Dimension.owner], [Measure.avg_amount]
        )
        # Should at minimum mention amount_cents or provide clarity
        assert "amount" in errors[0] or "Allowed" in errors[0]


# ===========================================================================
# 4. AggregationSpec — valid specs construct without error
# ===========================================================================


class TestAggregationSpecValid:
    def test_deal_owner_count(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.owner],
            measures=[Measure.count],
        )
        assert spec.kind is ReportKind.deal
        assert Dimension.owner in spec.dimensions
        assert Measure.count in spec.measures

    def test_deal_stage_sum_amount(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.stage],
            measures=[Measure.sum_amount, Measure.count],
        )
        assert Measure.sum_amount in spec.measures

    def test_deal_avg_cycle_time(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.owner],
            measures=[Measure.avg_cycle_time],
        )
        assert spec.measures == [Measure.avg_cycle_time]

    def test_task_avg_cycle_time(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.task,
            dimensions=[Dimension.owner],
            measures=[Measure.avg_cycle_time],
        )
        assert spec.measures == [Measure.avg_cycle_time]

    def test_date_period_with_period_bucket(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.date_period],
            measures=[Measure.count],
            period_bucket=PeriodBucket.month,
        )
        assert spec.period_bucket is PeriodBucket.month

    def test_with_date_range(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.lead,
            dimensions=[Dimension.source],
            measures=[Measure.count],
            date_from=datetime.date(2026, 1, 1),
            date_to=datetime.date(2026, 6, 30),
        )
        assert spec.date_from == datetime.date(2026, 1, 1)
        assert spec.date_to == datetime.date(2026, 6, 30)

    def test_with_filters(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.owner],
            measures=[Measure.count],
            filters=[ReportFilter(field="source", op="eq", value="referral")],
        )
        assert len(spec.filters) == 1
        assert spec.filters[0].field == "source"

    def test_with_workspace_id(self) -> None:
        ws_id = str(uuid.uuid7())
        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.owner],
            measures=[Measure.count],
            workspace_id=ws_id,
        )
        assert spec.workspace_id == ws_id

    def test_activity_owner_count(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.activity,
            dimensions=[Dimension.owner],
            measures=[Measure.count],
        )
        assert spec.kind is ReportKind.activity


# ===========================================================================
# 5. AggregationSpec — date_period without period_bucket rejected
# ===========================================================================


class TestAggregationSpecDatePeriod:
    def test_date_period_without_bucket_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AggregationSpec(
                kind=ReportKind.deal,
                dimensions=[Dimension.date_period],
                measures=[Measure.count],
                period_bucket=None,  # explicitly missing
            )
        assert "period_bucket" in str(exc_info.value)

    def test_date_period_with_day_bucket_ok(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.date_period],
            measures=[Measure.count],
            period_bucket=PeriodBucket.day,
        )
        assert spec.period_bucket is PeriodBucket.day

    def test_date_period_with_week_bucket_ok(self) -> None:
        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.date_period],
            measures=[Measure.count],
            period_bucket=PeriodBucket.week,
        )
        assert spec.period_bucket is PeriodBucket.week

    def test_no_date_period_period_bucket_optional(self) -> None:
        """When date_period is NOT in dimensions, period_bucket is optional."""
        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.owner],
            measures=[Measure.count],
            period_bucket=None,
        )
        assert spec.period_bucket is None


# ===========================================================================
# 6. AggregationSpec — invalid combos raise via model_validator
# ===========================================================================


class TestAggregationSpecInvalidCombos:
    def test_avg_cycle_time_on_lead_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AggregationSpec(
                kind=ReportKind.lead,
                dimensions=[Dimension.owner],
                measures=[Measure.avg_cycle_time],
            )
        assert "avg_cycle_time" in str(exc_info.value)

    def test_avg_cycle_time_on_activity_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AggregationSpec(
                kind=ReportKind.activity,
                dimensions=[Dimension.owner],
                measures=[Measure.avg_cycle_time],
            )
        assert "avg_cycle_time" in str(exc_info.value)

    def test_sum_amount_on_lead_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AggregationSpec(
                kind=ReportKind.lead,
                dimensions=[Dimension.owner],
                measures=[Measure.sum_amount],
            )
        assert "sum_amount" in str(exc_info.value)

    def test_sum_amount_on_activity_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AggregationSpec(
                kind=ReportKind.activity,
                dimensions=[Dimension.owner],
                measures=[Measure.sum_amount],
            )
        assert "sum_amount" in str(exc_info.value)

    def test_avg_amount_on_task_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AggregationSpec(
                kind=ReportKind.task,
                dimensions=[Dimension.owner],
                measures=[Measure.avg_amount],
            )
        assert "avg_amount" in str(exc_info.value)

    def test_invalid_dimension_for_kind_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AggregationSpec(
                kind=ReportKind.lead,
                dimensions=[Dimension.stage],
                measures=[Measure.count],
            )
        assert "stage" in str(exc_info.value)

    def test_kind_dimension_on_deal_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AggregationSpec(
                kind=ReportKind.deal,
                dimensions=[Dimension.kind],
                measures=[Measure.count],
            )
        assert "kind" in str(exc_info.value).lower()

    def test_status_dimension_on_deal_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            AggregationSpec(
                kind=ReportKind.deal,
                dimensions=[Dimension.status],
                measures=[Measure.count],
            )
        assert "status" in str(exc_info.value)


# ===========================================================================
# 7. AggRow and AggTotals round-trip
# ===========================================================================


class TestResultDTOs:
    def test_agg_row_round_trip(self) -> None:
        row = AggRow(
            dimension_values={"owner": "alice@example.com", "stage": "Proposal"},
            measure_values={"count": 12, "sum_amount": 480_000},
        )
        data = row.model_dump()
        assert data["dimension_values"]["owner"] == "alice@example.com"
        assert data["dimension_values"]["stage"] == "Proposal"
        assert data["measure_values"]["count"] == 12
        assert data["measure_values"]["sum_amount"] == 480_000

    def test_agg_row_empty_defaults(self) -> None:
        row = AggRow()
        data = row.model_dump()
        assert data["dimension_values"] == {}
        assert data["measure_values"] == {}

    def test_agg_totals_round_trip(self) -> None:
        totals = AggTotals(totals={"count": 45, "sum_amount": 2_400_000})
        data = totals.model_dump()
        assert data["totals"]["count"] == 45
        assert data["totals"]["sum_amount"] == 2_400_000

    def test_agg_totals_empty_defaults(self) -> None:
        totals = AggTotals()
        data = totals.model_dump()
        assert data["totals"] == {}

    def test_agg_row_reconstruct(self) -> None:
        row = AggRow(
            dimension_values={"owner": "bob"},
            measure_values={"count": 3},
        )
        rebuilt = AggRow.model_validate(row.model_dump())
        assert rebuilt.dimension_values == row.dimension_values
        assert rebuilt.measure_values == row.measure_values

    def test_agg_totals_reconstruct(self) -> None:
        totals = AggTotals(totals={"count": 10})
        rebuilt = AggTotals.model_validate(totals.model_dump())
        assert rebuilt.totals == totals.totals

    def test_agg_row_with_date_period_value(self) -> None:
        """date_period dimension value can be a date string."""
        row = AggRow(
            dimension_values={"date_period": "2026-06"},
            measure_values={"count": 7},
        )
        assert row.dimension_values["date_period"] == "2026-06"


# ===========================================================================
# 8. ReportDefinition DSL schemas
# ===========================================================================


class TestReportDefinition:
    def test_valid_deal_definition(self) -> None:
        defn = ReportDefinition(
            kind=ReportKind.deal,
            dimensions=[Dimension.owner],
            measures=[Measure.count],
        )
        assert defn.kind is ReportKind.deal

    def test_valid_lead_definition_with_date_range(self) -> None:
        defn = ReportDefinition(
            kind=ReportKind.lead,
            dimensions=[Dimension.source],
            measures=[Measure.count],
            date_from=_TODAY,
            date_to=_TODAY,
        )
        assert defn.date_from == _TODAY

    def test_valid_definition_with_filters(self) -> None:
        defn = ReportDefinition(
            kind=ReportKind.deal,
            dimensions=[Dimension.stage],
            measures=[Measure.sum_amount],
            filters=[ReportFilter(field="owner_user_id", op="eq", value=str(uuid.uuid7()))],
        )
        assert len(defn.filters) == 1

    def test_valid_definition_with_period_bucket(self) -> None:
        defn = ReportDefinition(
            kind=ReportKind.deal,
            dimensions=[Dimension.date_period],
            measures=[Measure.count],
            period_bucket=PeriodBucket.month,
        )
        assert defn.period_bucket is PeriodBucket.month

    def test_definition_round_trip(self) -> None:
        defn = ReportDefinition(
            kind=ReportKind.task,
            dimensions=[Dimension.status],
            measures=[Measure.count],
        )
        data = defn.model_dump()
        rebuilt = ReportDefinition.model_validate(data)
        assert rebuilt.kind is defn.kind
        assert rebuilt.dimensions == defn.dimensions
        assert rebuilt.measures == defn.measures

    def test_definition_invalid_kind_raises(self) -> None:
        with pytest.raises(ValidationError):
            ReportDefinition(
                kind="invoice",  # type: ignore[arg-type]
                dimensions=[Dimension.owner],
                measures=[Measure.count],
            )

    def test_definition_empty_dimensions_raises(self) -> None:
        with pytest.raises(ValidationError):
            ReportDefinition(
                kind=ReportKind.deal,
                dimensions=[],
                measures=[Measure.count],
            )

    def test_definition_empty_measures_raises(self) -> None:
        with pytest.raises(ValidationError):
            ReportDefinition(
                kind=ReportKind.deal,
                dimensions=[Dimension.owner],
                measures=[],
            )


# ===========================================================================
# 9. Report CRUD DTOs
# ===========================================================================


class TestReportCrudDTOs:
    def test_report_create_round_trip(self) -> None:
        body = ReportCreate(
            name="Deals by owner",
            definition=ReportDefinition(
                kind=ReportKind.deal,
                dimensions=[Dimension.owner],
                measures=[Measure.count],
            ),
            visibility="private",
        )
        data = body.model_dump()
        assert data["name"] == "Deals by owner"
        assert data["visibility"] == "private"
        assert data["definition"]["kind"] == "deal"

    def test_report_create_workspace_visibility(self) -> None:
        body = ReportCreate(
            name="Team Report",
            definition=ReportDefinition(
                kind=ReportKind.lead,
                dimensions=[Dimension.source],
                measures=[Measure.count],
            ),
            visibility="workspace",
        )
        assert body.visibility == "workspace"

    def test_report_create_invalid_visibility_raises(self) -> None:
        with pytest.raises(ValidationError):
            ReportCreate(
                name="Bad Vis",
                definition=ReportDefinition(
                    kind=ReportKind.deal,
                    dimensions=[Dimension.owner],
                    measures=[Measure.count],
                ),
                visibility="public",  # not valid
            )

    def test_report_create_name_omitted_defaults_to_none(self) -> None:
        """name is optional — omitting it entirely must be valid (name=None)."""
        body = ReportCreate(
            definition=ReportDefinition(
                kind=ReportKind.deal,
                dimensions=[Dimension.owner],
                measures=[Measure.count],
            ),
        )
        assert body.name is None

    def test_report_create_name_explicit_none_valid(self) -> None:
        body = ReportCreate(
            name=None,
            definition=ReportDefinition(
                kind=ReportKind.deal,
                dimensions=[Dimension.owner],
                measures=[Measure.count],
            ),
        )
        assert body.name is None

    def test_report_create_name_blank_string_valid(self) -> None:
        """Blank/whitespace name is accepted at the schema level — the
        service layer is responsible for treating it as "auto-generate"."""
        body = ReportCreate(
            name="   ",
            definition=ReportDefinition(
                kind=ReportKind.deal,
                dimensions=[Dimension.owner],
                measures=[Measure.count],
            ),
        )
        assert body.name == "   "

    def test_report_create_name_too_long_raises(self) -> None:
        with pytest.raises(ValidationError):
            ReportCreate(
                name="x" * 257,
                definition=ReportDefinition(
                    kind=ReportKind.deal,
                    dimensions=[Dimension.owner],
                    measures=[Measure.count],
                ),
            )

    def test_report_update_partial(self) -> None:
        body = ReportUpdate(name="Updated Name")
        assert body.name == "Updated Name"
        assert body.definition is None
        assert body.visibility is None

    def test_report_update_all_none_valid(self) -> None:
        """A fully-None update is valid (no-op patch)."""
        body = ReportUpdate()
        data = body.model_dump()
        assert data["name"] is None
        assert data["definition"] is None
        assert data["visibility"] is None

    def test_report_out_round_trip(self) -> None:
        rpt = _make_report_out()
        data = rpt.model_dump()
        assert "id" in data
        assert "workspace_id" in data
        assert "owner_user_id" in data
        assert "name" in data
        assert "definition" in data
        assert "visibility" in data
        assert "created_at" in data
        assert "updated_at" in data

    def test_report_out_reconstruct(self) -> None:
        rpt = _make_report_out()
        rebuilt = ReportOut.model_validate(rpt.model_dump())
        assert rebuilt.id == rpt.id
        assert rebuilt.name == rpt.name

    def test_report_list_out_empty(self) -> None:
        listing = ReportListOut()
        assert listing.items == []
        assert listing.total == 0

    def test_report_list_out_with_items(self) -> None:
        ws_id = uuid.uuid7()
        listing = ReportListOut(
            items=[_make_report_out(workspace_id=ws_id)],
            total=1,
        )
        assert len(listing.items) == 1
        assert listing.total == 1


# ===========================================================================
# 10. ReportRunOut response DTO
# ===========================================================================


class TestReportRunOut:
    def test_run_out_defaults(self) -> None:
        run = ReportRunOut()
        data = run.model_dump()
        assert data["rows"] == []
        assert data["totals"]["totals"] == {}
        assert data["chart_config"] == {}

    def test_run_out_with_data(self) -> None:
        run = ReportRunOut(
            rows=[
                AggRow(
                    dimension_values={"owner": "alice"},
                    measure_values={"count": 5},
                ),
                AggRow(
                    dimension_values={"owner": "bob"},
                    measure_values={"count": 3},
                ),
            ],
            totals=AggTotals(totals={"count": 8}),
            chart_config={"type": "bar", "xKey": "owner"},
        )
        data = run.model_dump()
        assert len(data["rows"]) == 2
        assert data["totals"]["totals"]["count"] == 8
        assert data["chart_config"]["type"] == "bar"

    def test_run_out_round_trip(self) -> None:
        run = ReportRunOut(
            rows=[AggRow(dimension_values={"stage": "Proposal"}, measure_values={"count": 7})],
            totals=AggTotals(totals={"count": 7}),
            chart_config={"type": "pie"},
        )
        rebuilt = ReportRunOut.model_validate(run.model_dump())
        assert rebuilt.rows[0].dimension_values["stage"] == "Proposal"
        assert rebuilt.totals.totals["count"] == 7
        assert rebuilt.chart_config["type"] == "pie"


# ===========================================================================
# Report filter schema
# ===========================================================================


class TestReportFilter:
    def test_filter_eq_default(self) -> None:
        f = ReportFilter(field="source", value="referral")
        assert f.op == "eq"
        assert f.field == "source"
        assert f.value == "referral"

    def test_filter_in_op(self) -> None:
        f = ReportFilter(field="owner_user_id", op="in", value=["id1", "id2"])
        assert f.op == "in"
        assert f.value == ["id1", "id2"]

    def test_filter_invalid_op_raises(self) -> None:
        with pytest.raises(ValidationError):
            ReportFilter(field="source", op="like", value="ref%")

    def test_filter_empty_field_raises(self) -> None:
        with pytest.raises(ValidationError):
            ReportFilter(field="", op="eq", value="x")

    def test_filter_neq_op(self) -> None:
        f = ReportFilter(field="status", op="neq", value="closed")
        assert f.op == "neq"

    def test_filter_not_in_op(self) -> None:
        f = ReportFilter(field="source", op="not_in", value=["spam"])
        assert f.op == "not_in"
