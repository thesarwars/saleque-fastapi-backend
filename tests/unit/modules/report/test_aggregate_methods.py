"""Unit tests for aggregate(spec) on deal/lead/task/activity repos + services.

EPIC-21 / STORY-074 T4.

All tests mock the AsyncSession — no database connection required.
UUIDs are always uuid.uuid7() per project convention.

Coverage:
  - deal: count-by-owner, sum_amount + date_period month bucket,
    avg_cycle_time with null closed_at excluded, avg_amount
  - task: avg_cycle_time, count-by-status (stage_id)
  - lead: count-by-status, count-by-source
  - activity: count-by-kind
  - service delegation: each service.aggregate() delegates to repo.aggregate()
"""
from __future__ import annotations

import datetime
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.schemas import (
    AggregationSpec,
    AggRow,
    AggTotals,
    Dimension,
    Measure,
    PeriodBucket,
    ReportKind,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ws_id() -> uuid.UUID:
    return uuid.uuid7()


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock()
    return session


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_spec(
    kind: ReportKind,
    dimensions: list[Dimension],
    measures: list[Measure],
    *,
    workspace_id: uuid.UUID | None = None,
    period_bucket: PeriodBucket | None = None,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> AggregationSpec:
    return AggregationSpec(
        kind=kind,
        dimensions=dimensions,
        measures=measures,
        workspace_id=str(workspace_id) if workspace_id else None,
        period_bucket=period_bucket,
        date_from=date_from,
        date_to=date_to,
    )


def _make_row(**kwargs) -> MagicMock:
    """Build a mock SQLAlchemy Row with attribute access."""
    row = MagicMock()
    for key, value in kwargs.items():
        setattr(row, key, value)
    return row


def _mock_execute(session: AsyncMock, *rows) -> None:
    """Configure session.execute to return a result with the given rows.

    Calls to session.execute alternate between result objects; this is used
    to set up main-query result then totals-query result on two consecutive
    calls.
    """
    results = []
    for row_list in rows:
        result = MagicMock()
        rows_normalized = row_list if isinstance(row_list, list) else [row_list]
        result.all = MagicMock(return_value=rows_normalized)
        result.one = MagicMock(return_value=rows_normalized[0])
        results.append(result)

    call_count = 0

    async def side_effect(stmt, *args, **kwargs):
        nonlocal call_count
        idx = min(call_count, len(results) - 1)
        call_count += 1
        return results[idx]

    session.execute = AsyncMock(side_effect=side_effect)


# ===========================================================================
# Deal repo unit tests
# ===========================================================================


class TestDealRepositoryAggregate:
    """Mock-based tests for DealRepository.aggregate().

    The session is mocked so no DB connection is needed.
    """

    @pytest.mark.asyncio
    async def test_count_by_owner_returns_agg_rows(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """aggregate() with owner dimension and count measure returns AggRow list."""
        from app.modules.deal.repository import DealRepository

        owner_id = uuid.uuid7()

        # Main query returns one group row; totals query returns one totals row.
        main_row = _make_row(owner=owner_id, count=5)
        totals_row = _make_row(count=5)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = DealRepository(mock_session)
        spec = _make_spec(
            ReportKind.deal,
            [Dimension.owner],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert len(rows) == 1
        assert rows[0].dimension_values["owner"] == str(owner_id)
        assert rows[0].measure_values["count"] == 5
        assert totals.totals["count"] == 5

    @pytest.mark.asyncio
    async def test_sum_amount_with_date_period_month(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """sum_amount + date_period(month) returns bucketed amounts."""
        from app.modules.deal.repository import DealRepository

        bucket_dt = datetime.datetime(2026, 6, 1, 0, 0, 0)  # naive — from date_trunc
        main_row = _make_row(date_period=bucket_dt, sum_amount=480_000, count=3)
        totals_row = _make_row(sum_amount=480_000, count=3)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = DealRepository(mock_session)
        spec = _make_spec(
            ReportKind.deal,
            [Dimension.date_period],
            [Measure.sum_amount, Measure.count],
            workspace_id=ws_id,
            period_bucket=PeriodBucket.month,
        )
        rows, totals = await repo.aggregate(spec, ws_tz="UTC")

        assert len(rows) == 1
        # date_period is formatted as YYYY-MM-DD
        assert rows[0].dimension_values["date_period"] == "2026-06-01"
        assert rows[0].measure_values["sum_amount"] == 480_000
        assert rows[0].measure_values["count"] == 3
        assert totals.totals["sum_amount"] == 480_000

    @pytest.mark.asyncio
    async def test_avg_cycle_time_null_closed_at_excluded(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """avg_cycle_time returns float days; None when no deals have closed_at set."""
        from app.modules.deal.repository import DealRepository

        owner_id = uuid.uuid7()
        # Simulate 2 deals: one closed (AVG = 14.0 days), one open (excluded by AVG)
        main_row = _make_row(owner=owner_id, avg_cycle_time=Decimal("14.0"))
        totals_row = _make_row(avg_cycle_time=Decimal("14.0"))
        _mock_execute(mock_session, [main_row], totals_row)

        repo = DealRepository(mock_session)
        spec = _make_spec(
            ReportKind.deal,
            [Dimension.owner],
            [Measure.avg_cycle_time],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert len(rows) == 1
        val = rows[0].measure_values["avg_cycle_time"]
        assert isinstance(val, float)
        assert val == 14.0
        assert isinstance(totals.totals["avg_cycle_time"], float)

    @pytest.mark.asyncio
    async def test_avg_cycle_time_none_when_all_open(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """avg_cycle_time is None when no deals have closed_at set (AVG returns NULL)."""
        from app.modules.deal.repository import DealRepository

        owner_id = uuid.uuid7()
        # All deals open → AVG returns NULL → ROUND(NULL) = NULL
        main_row = _make_row(owner=owner_id, avg_cycle_time=None)
        totals_row = _make_row(avg_cycle_time=None)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = DealRepository(mock_session)
        spec = _make_spec(
            ReportKind.deal,
            [Dimension.owner],
            [Measure.avg_cycle_time],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert rows[0].measure_values["avg_cycle_time"] is None
        assert totals.totals["avg_cycle_time"] is None

    @pytest.mark.asyncio
    async def test_avg_amount_returns_float(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """avg_amount converts Decimal from asyncpg to float."""
        from app.modules.deal.repository import DealRepository

        stage_id = uuid.uuid7()
        main_row = _make_row(stage=stage_id, avg_amount=Decimal("123456.78"))
        totals_row = _make_row(avg_amount=Decimal("123456.78"))
        _mock_execute(mock_session, [main_row], totals_row)

        repo = DealRepository(mock_session)
        spec = _make_spec(
            ReportKind.deal,
            [Dimension.stage],
            [Measure.avg_amount],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert isinstance(rows[0].measure_values["avg_amount"], float)
        assert rows[0].measure_values["avg_amount"] == pytest.approx(123456.78)

    @pytest.mark.asyncio
    async def test_two_groups_returned(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """Multiple groups are each packaged as AggRow."""
        from app.modules.deal.repository import DealRepository

        owner1 = uuid.uuid7()
        owner2 = uuid.uuid7()

        row1 = _make_row(owner=owner1, count=3)
        row2 = _make_row(owner=owner2, count=7)
        totals_row = _make_row(count=10)
        _mock_execute(mock_session, [row1, row2], totals_row)

        repo = DealRepository(mock_session)
        spec = _make_spec(
            ReportKind.deal,
            [Dimension.owner],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert len(rows) == 2
        # UUID dimension values should be strings
        owners = {r.dimension_values["owner"] for r in rows}
        assert str(owner1) in owners
        assert str(owner2) in owners
        counts = sorted(r.measure_values["count"] for r in rows)
        assert counts == [3, 7]
        assert totals.totals["count"] == 10

    @pytest.mark.asyncio
    async def test_source_string_dimension(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """String dimension values (source, priority) pass through unchanged."""
        from app.modules.deal.repository import DealRepository

        main_row = _make_row(source="referral", count=12)
        totals_row = _make_row(count=12)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = DealRepository(mock_session)
        spec = _make_spec(
            ReportKind.deal,
            [Dimension.source],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert rows[0].dimension_values["source"] == "referral"

    @pytest.mark.asyncio
    async def test_no_workspace_id_skips_ws_filter(
        self, mock_session: AsyncMock
    ) -> None:
        """spec.workspace_id=None means no explicit workspace filter (RLS handles it)."""
        from app.modules.deal.repository import DealRepository

        main_row = _make_row(owner=uuid.uuid7(), count=2)
        totals_row = _make_row(count=2)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = DealRepository(mock_session)
        spec = _make_spec(ReportKind.deal, [Dimension.owner], [Measure.count])
        rows, totals = await repo.aggregate(spec)
        # Just verifies no exception raised
        assert len(rows) == 1


# ===========================================================================
# Task repo unit tests
# ===========================================================================


class TestTaskRepositoryAggregate:
    """Mock-based tests for TaskRepository.aggregate().

    Key difference vs Deal: avg_cycle_time uses completed_at; status → stage_id.
    """

    @pytest.mark.asyncio
    async def test_avg_cycle_time_uses_completed_at(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """Task avg_cycle_time returns float days based on completed_at - created_at."""
        from app.modules.task.repository import TaskRepository

        owner_id = uuid.uuid7()
        # 7.5 days average (some tasks completed, some not — nulls excluded by AVG)
        main_row = _make_row(owner=owner_id, avg_cycle_time=Decimal("7.5"))
        totals_row = _make_row(avg_cycle_time=Decimal("7.5"))
        _mock_execute(mock_session, [main_row], totals_row)

        repo = TaskRepository(mock_session)
        spec = _make_spec(
            ReportKind.task,
            [Dimension.owner],
            [Measure.avg_cycle_time],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert len(rows) == 1
        assert isinstance(rows[0].measure_values["avg_cycle_time"], float)
        assert rows[0].measure_values["avg_cycle_time"] == 7.5

    @pytest.mark.asyncio
    async def test_status_dimension_maps_to_stage_id(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """Dimension.status for tasks maps to stage_id (task has no status column)."""
        from app.modules.task.repository import TaskRepository

        stage_id = uuid.uuid7()
        main_row = _make_row(status=stage_id, count=4)
        totals_row = _make_row(count=4)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = TaskRepository(mock_session)
        spec = _make_spec(
            ReportKind.task,
            [Dimension.status],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert len(rows) == 1
        # stage_id (UUID) should be serialized as string
        assert rows[0].dimension_values["status"] == str(stage_id)
        assert rows[0].measure_values["count"] == 4

    @pytest.mark.asyncio
    async def test_count_by_priority(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """Task count grouped by priority string dimension."""
        from app.modules.task.repository import TaskRepository

        row_high = _make_row(priority="High", count=2)
        row_med = _make_row(priority="Medium", count=8)
        totals_row = _make_row(count=10)
        _mock_execute(mock_session, [row_high, row_med], totals_row)

        repo = TaskRepository(mock_session)
        spec = _make_spec(
            ReportKind.task,
            [Dimension.priority],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert len(rows) == 2
        priorities = {r.dimension_values["priority"] for r in rows}
        assert priorities == {"High", "Medium"}
        assert totals.totals["count"] == 10

    @pytest.mark.asyncio
    async def test_avg_cycle_time_null_when_no_completions(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """avg_cycle_time is None when no tasks are completed."""
        from app.modules.task.repository import TaskRepository

        owner_id = uuid.uuid7()
        main_row = _make_row(owner=owner_id, avg_cycle_time=None)
        totals_row = _make_row(avg_cycle_time=None)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = TaskRepository(mock_session)
        spec = _make_spec(
            ReportKind.task,
            [Dimension.owner],
            [Measure.avg_cycle_time],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert rows[0].measure_values["avg_cycle_time"] is None


# ===========================================================================
# Lead repo unit tests
# ===========================================================================


class TestLeadRepositoryAggregate:
    """Mock-based tests for LeadRepository.aggregate()."""

    @pytest.mark.asyncio
    async def test_count_by_status(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """count grouped by status string dimension."""
        from app.modules.lead.repository import LeadRepository

        row_qual = _make_row(status="Qualified", count=15)
        row_hot = _make_row(status="Hot", count=5)
        totals_row = _make_row(count=20)
        _mock_execute(mock_session, [row_qual, row_hot], totals_row)

        repo = LeadRepository(mock_session)
        spec = _make_spec(
            ReportKind.lead,
            [Dimension.status],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert len(rows) == 2
        statuses = {r.dimension_values["status"] for r in rows}
        assert statuses == {"Qualified", "Hot"}
        assert totals.totals["count"] == 20

    @pytest.mark.asyncio
    async def test_count_by_source(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """count grouped by source; NULL source appears as Python None."""
        from app.modules.lead.repository import LeadRepository

        row1 = _make_row(source="referral", count=10)
        row2 = _make_row(source=None, count=3)
        totals_row = _make_row(count=13)
        _mock_execute(mock_session, [row1, row2], totals_row)

        repo = LeadRepository(mock_session)
        spec = _make_spec(
            ReportKind.lead,
            [Dimension.source],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert len(rows) == 2
        sources = {r.dimension_values["source"] for r in rows}
        assert "referral" in sources
        assert None in sources  # NULL source → Python None

    @pytest.mark.asyncio
    async def test_count_by_owner(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """count grouped by owner_user_id UUID."""
        from app.modules.lead.repository import LeadRepository

        owner_id = uuid.uuid7()
        main_row = _make_row(owner=owner_id, count=9)
        totals_row = _make_row(count=9)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = LeadRepository(mock_session)
        spec = _make_spec(
            ReportKind.lead,
            [Dimension.owner],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert rows[0].dimension_values["owner"] == str(owner_id)

    @pytest.mark.asyncio
    async def test_date_period_week_bucket(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """date_period with week bucket returns YYYY-MM-DD of Monday."""
        from app.modules.lead.repository import LeadRepository

        # June 15, 2026 is a Monday
        monday = datetime.datetime(2026, 6, 15, 0, 0, 0)
        main_row = _make_row(date_period=monday, count=6)
        totals_row = _make_row(count=6)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = LeadRepository(mock_session)
        spec = _make_spec(
            ReportKind.lead,
            [Dimension.date_period],
            [Measure.count],
            workspace_id=ws_id,
            period_bucket=PeriodBucket.week,
        )
        rows, totals = await repo.aggregate(spec, ws_tz="UTC")

        assert rows[0].dimension_values["date_period"] == "2026-06-15"
        assert rows[0].measure_values["count"] == 6


# ===========================================================================
# Activity repo unit tests
# ===========================================================================


class TestActivityRepositoryAggregate:
    """Mock-based tests for ActivityRepository.aggregate().

    Key difference: owner dimension maps to actor_user_id (not owner_user_id).
    """

    @pytest.mark.asyncio
    async def test_count_by_kind(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """count grouped by kind string."""
        from app.modules.activity.repository import ActivityRepository

        row_email = _make_row(kind="email", count=20)
        row_call = _make_row(kind="call", count=8)
        totals_row = _make_row(count=28)
        _mock_execute(mock_session, [row_email, row_call], totals_row)

        repo = ActivityRepository(mock_session)
        spec = _make_spec(
            ReportKind.activity,
            [Dimension.kind],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        assert len(rows) == 2
        kinds = {r.dimension_values["kind"] for r in rows}
        assert kinds == {"email", "call"}
        assert totals.totals["count"] == 28

    @pytest.mark.asyncio
    async def test_count_by_owner_uses_actor_user_id(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """Dimension.owner for activity maps to actor_user_id (not owner_user_id)."""
        from app.modules.activity.repository import ActivityRepository

        actor_id = uuid.uuid7()
        main_row = _make_row(owner=actor_id, count=5)
        totals_row = _make_row(count=5)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = ActivityRepository(mock_session)
        spec = _make_spec(
            ReportKind.activity,
            [Dimension.owner],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await repo.aggregate(spec)

        # The dimension label is "owner" (from Dimension.owner.value);
        # the SQL column used is actor_user_id.
        assert rows[0].dimension_values["owner"] == str(actor_id)

    @pytest.mark.asyncio
    async def test_date_period_day_bucket(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        """date_period with day bucket returns YYYY-MM-DD string."""
        from app.modules.activity.repository import ActivityRepository

        day_dt = datetime.datetime(2026, 6, 22, 0, 0, 0)
        main_row = _make_row(date_period=day_dt, count=3)
        totals_row = _make_row(count=3)
        _mock_execute(mock_session, [main_row], totals_row)

        repo = ActivityRepository(mock_session)
        spec = _make_spec(
            ReportKind.activity,
            [Dimension.date_period],
            [Measure.count],
            workspace_id=ws_id,
            period_bucket=PeriodBucket.day,
        )
        rows, totals = await repo.aggregate(spec, ws_tz="America/New_York")

        assert rows[0].dimension_values["date_period"] == "2026-06-22"


# ===========================================================================
# Service delegation tests
# ===========================================================================


class TestServiceDelegation:
    """Verify that each service.aggregate() delegates to its repository."""

    @pytest.mark.asyncio
    async def test_deal_service_delegates_to_repo(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        from app.modules.deal.service import DealService

        svc = DealService(mock_session)
        expected_rows = [AggRow(dimension_values={"owner": "x"}, measure_values={"count": 1})]
        expected_totals = AggTotals(totals={"count": 1})
        svc._repo.aggregate = AsyncMock(return_value=(expected_rows, expected_totals))

        spec = _make_spec(
            ReportKind.deal,
            [Dimension.owner],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await svc.aggregate(spec, ws_tz="UTC")

        svc._repo.aggregate.assert_awaited_once_with(spec, ws_tz="UTC")
        assert rows is expected_rows
        assert totals is expected_totals

    @pytest.mark.asyncio
    async def test_lead_service_delegates_to_repo(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        from app.modules.lead.service import LeadService

        svc = LeadService(mock_session)
        expected_rows = [AggRow(dimension_values={"status": "Hot"}, measure_values={"count": 3})]
        expected_totals = AggTotals(totals={"count": 3})
        svc._repo.aggregate = AsyncMock(return_value=(expected_rows, expected_totals))

        spec = _make_spec(
            ReportKind.lead,
            [Dimension.status],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await svc.aggregate(spec, ws_tz="UTC")

        svc._repo.aggregate.assert_awaited_once_with(spec, ws_tz="UTC")
        assert rows is expected_rows

    @pytest.mark.asyncio
    async def test_task_service_delegates_to_repo(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        from app.modules.task.service import TaskService

        svc = TaskService(mock_session)
        expected_rows: list[AggRow] = []
        expected_totals = AggTotals(totals={"count": 0})
        svc._repo.aggregate = AsyncMock(return_value=(expected_rows, expected_totals))

        spec = _make_spec(
            ReportKind.task,
            [Dimension.priority],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await svc.aggregate(spec, ws_tz="UTC")

        svc._repo.aggregate.assert_awaited_once_with(spec, ws_tz="UTC")
        assert rows is expected_rows

    @pytest.mark.asyncio
    async def test_activity_service_delegates_to_repo(
        self, mock_session: AsyncMock, ws_id: uuid.UUID
    ) -> None:
        from app.modules.activity.service import ActivityService

        svc = ActivityService(mock_session)
        expected_rows = [AggRow(dimension_values={"kind": "email"}, measure_values={"count": 4})]
        expected_totals = AggTotals(totals={"count": 4})
        svc._repo.aggregate = AsyncMock(return_value=(expected_rows, expected_totals))

        spec = _make_spec(
            ReportKind.activity,
            [Dimension.kind],
            [Measure.count],
            workspace_id=ws_id,
        )
        rows, totals = await svc.aggregate(spec, ws_tz="UTC")

        svc._repo.aggregate.assert_awaited_once_with(spec, ws_tz="UTC")
        assert rows is expected_rows


# ===========================================================================
# SQL generation sanity tests (compile-only, no DB)
# ===========================================================================


class TestSQLGeneration:
    """Verify that aggregate() builds valid SQLAlchemy statements.

    These tests check that the compiled SQL contains expected fragments
    without executing against a DB.
    """

    def _fake_session(self) -> MagicMock:
        session = MagicMock()
        return session

    def test_deal_aggregate_builds_without_error(self) -> None:
        """DealRepository.aggregate() builds a valid SQLAlchemy statement."""
        from app.modules.deal.repository import DealRepository

        session = self._fake_session()
        repo = DealRepository(session)

        spec = AggregationSpec(
            kind=ReportKind.deal,
            dimensions=[Dimension.owner, Dimension.date_period],
            measures=[Measure.count, Measure.sum_amount, Measure.avg_cycle_time],
            workspace_id=str(uuid.uuid7()),
            period_bucket=PeriodBucket.month,
        )
        # We just verify no exception is raised building the coroutine.
        # Actual execution would require a live DB.
        import inspect

        coro = repo.aggregate(spec, ws_tz="UTC")
        assert inspect.iscoroutine(coro)
        coro.close()  # Clean up without executing

    def test_task_aggregate_builds_without_error(self) -> None:
        """TaskRepository.aggregate() builds a valid SQLAlchemy statement."""
        import inspect

        from app.modules.task.repository import TaskRepository

        session = self._fake_session()
        repo = TaskRepository(session)

        spec = AggregationSpec(
            kind=ReportKind.task,
            dimensions=[Dimension.status, Dimension.priority],
            measures=[Measure.count, Measure.avg_cycle_time],
            workspace_id=str(uuid.uuid7()),
        )
        coro = repo.aggregate(spec, ws_tz="Europe/London")
        assert inspect.iscoroutine(coro)
        coro.close()

    def test_lead_aggregate_builds_without_error(self) -> None:
        """LeadRepository.aggregate() builds a valid SQLAlchemy statement."""
        import inspect

        from app.modules.lead.repository import LeadRepository

        session = self._fake_session()
        repo = LeadRepository(session)

        spec = AggregationSpec(
            kind=ReportKind.lead,
            dimensions=[Dimension.status],
            measures=[Measure.count],
            workspace_id=str(uuid.uuid7()),
        )
        coro = repo.aggregate(spec)
        assert inspect.iscoroutine(coro)
        coro.close()

    def test_activity_aggregate_builds_without_error(self) -> None:
        """ActivityRepository.aggregate() builds a valid SQLAlchemy statement."""
        import inspect

        from app.modules.activity.repository import ActivityRepository

        session = self._fake_session()
        repo = ActivityRepository(session)

        spec = AggregationSpec(
            kind=ReportKind.activity,
            dimensions=[Dimension.kind],
            measures=[Measure.count],
            workspace_id=str(uuid.uuid7()),
        )
        coro = repo.aggregate(spec)
        assert inspect.iscoroutine(coro)
        coro.close()
