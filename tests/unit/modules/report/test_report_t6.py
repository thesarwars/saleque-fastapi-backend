"""Unit tests for T6 of EPIC-21 / STORY-074 — Saved Report Builder.

Covers:
  A. ReportRepository CRUD + soft-delete (deleted row not returned by get_by_id).
  B. ReportService.run() label resolution (owner id → name; stage id → name)
     with mocked PipelineService and AuthService.
  C. Redis 5-min cache — hit/miss semantics and different-definition miss.
  D. render_report_csv() — header row, data rows, column order.

All DB calls are mocked; no live database is required.  UUIDs are always
uuid.uuid7() per project convention.  Async tests use pytest-asyncio.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import AppError
from app.core.schemas import AggRow, AggTotals, Dimension, Measure, ReportKind
from app.modules.report.repository import ReportRepository
from app.modules.report.schemas import ReportDefinition
from app.modules.report.service import ReportService, _CACHE_TTL, _report_cache_key, render_report_csv
from app.modules.report.schemas import ReportRunOut

# ---------------------------------------------------------------------------
# Shared test data (UUIDv7 per project convention)
# ---------------------------------------------------------------------------

WS_ID = uuid.uuid7()
ORG_ID = uuid.uuid7()
OWNER_ID = uuid.uuid7()
REPORT_ID = uuid.uuid7()
STAGE_ID = uuid.uuid7()
PIPELINE_ID = uuid.uuid7()


def _make_defn(
    kind: ReportKind = ReportKind.deal,
    dimensions: list[Dimension] | None = None,
    measures: list[Measure] | None = None,
) -> ReportDefinition:
    return ReportDefinition(
        kind=kind,
        dimensions=dimensions or [Dimension.owner],
        measures=measures or [Measure.count],
    )


def _make_report(*, deleted_at=None) -> MagicMock:
    """Stub Report ORM object."""
    r = MagicMock()
    r.id = REPORT_ID
    r.workspace_id = WS_ID
    r.organization_id = ORG_ID
    r.owner_user_id = OWNER_ID
    r.name = "Test Report"
    r.definition = {"kind": "deal", "dimensions": ["owner"], "measures": ["count"]}
    r.visibility = "private"
    r.deleted_at = deleted_at
    return r


# ===========================================================================
# A. ReportRepository CRUD + soft-delete
# ===========================================================================


class TestReportRepository:
    """Unit tests for ReportRepository (mocked AsyncSession)."""

    @pytest.fixture
    def session(self) -> AsyncMock:
        return AsyncMock()

    @pytest.fixture
    def repo(self, session: AsyncMock) -> ReportRepository:
        return ReportRepository(session)

    # ------------------------------------------------------------------
    # A-1: create
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_create_adds_and_flushes(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """create() must call session.add(report) then session.flush()."""
        report = await repo.create(
            organization_id=ORG_ID,
            workspace_id=WS_ID,
            owner_user_id=OWNER_ID,
            name="My Report",
            definition={"kind": "deal", "dimensions": ["owner"], "measures": ["count"]},
            visibility="private",
        )

        session.add.assert_called_once_with(report)
        session.flush.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_returns_report_instance(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """create() must return a Report ORM instance."""
        from app.modules.report.models import Report

        result = await repo.create(
            organization_id=ORG_ID,
            workspace_id=WS_ID,
            owner_user_id=OWNER_ID,
            name="Report A",
            definition={"kind": "deal", "dimensions": ["owner"], "measures": ["count"]},
        )
        assert isinstance(result, Report)

    @pytest.mark.asyncio
    async def test_create_default_visibility_is_private(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """When visibility is omitted, the Report defaults to 'private'."""
        from app.modules.report.models import Report

        result = await repo.create(
            organization_id=ORG_ID,
            workspace_id=WS_ID,
            owner_user_id=OWNER_ID,
            name="Private Default",
            definition={"kind": "deal", "dimensions": ["owner"], "measures": ["count"]},
        )
        assert result.visibility == "private"

    # ------------------------------------------------------------------
    # A-2: get_by_id — existing row
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_get_by_id_returns_report_when_found(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """get_by_id returns the report when the mock scalar returns a report."""
        stub_report = _make_report()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = stub_report
        session.execute = AsyncMock(return_value=mock_result)

        result = await repo.get_by_id(REPORT_ID, workspace_id=WS_ID)

        assert result is stub_report
        session.execute.assert_awaited_once()

    # ------------------------------------------------------------------
    # A-3: get_by_id — deleted row not returned
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_get_by_id_returns_none_for_deleted(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """get_by_id must return None when the mock scalar returns None.

        This simulates the DB-level ``deleted_at IS NULL`` filter excluding
        the soft-deleted row from the result set.  The WHERE clause in the
        real query already enforces this; we verify that ``None`` from the
        scalar is passed through unchanged (not transformed or raised).
        """
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        session.execute = AsyncMock(return_value=mock_result)

        result = await repo.get_by_id(REPORT_ID, workspace_id=WS_ID)

        assert result is None

    # ------------------------------------------------------------------
    # A-4: list
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_list_returns_rows_and_total(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """list() must return (list[Report], total_count)."""
        stub_report = _make_report()

        # First execute → count query; second execute → list query
        count_result = MagicMock()
        count_result.scalar_one.return_value = 1

        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = [stub_report]

        session.execute = AsyncMock(side_effect=[count_result, list_result])

        rows, total = await repo.list(workspace_id=WS_ID)

        assert total == 1
        assert rows == [stub_report]
        assert session.execute.await_count == 2

    # ------------------------------------------------------------------
    # A-5: update
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_update_sets_fields_and_flushes(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """update() must set attributes on the report and flush."""
        stub = _make_report()
        result = await repo.update(stub, name="Renamed")

        assert stub.name == "Renamed"
        session.flush.assert_awaited_once()
        assert result is stub

    @pytest.mark.asyncio
    async def test_update_touches_updated_at(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """update() must refresh updated_at to the current UTC time."""
        import datetime

        stub = _make_report()
        stub.updated_at = datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)

        await repo.update(stub, name="New Name")

        # updated_at should have been changed from the original stub value
        assert stub.updated_at != datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)

    # ------------------------------------------------------------------
    # A-6: soft_delete
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_soft_delete_sets_deleted_at(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """soft_delete() must set deleted_at and flush (never hard-delete)."""
        stub = _make_report()
        stub.deleted_at = None

        await repo.soft_delete(stub)

        assert stub.deleted_at is not None
        session.flush.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_soft_delete_does_not_call_session_delete(
        self, repo: ReportRepository, session: AsyncMock
    ) -> None:
        """soft_delete() must NOT call session.delete() — no hard deletes."""
        stub = _make_report()
        await repo.soft_delete(stub)
        session.delete.assert_not_called()


# ===========================================================================
# B. run() — label resolution
# ===========================================================================


class TestRunLabelResolution:
    """Test that ReportService.run() resolves owner and stage labels correctly."""

    @pytest.fixture
    def session(self) -> AsyncMock:
        return AsyncMock()

    def _make_stage(self, stage_id: uuid.UUID, name: str) -> MagicMock:
        s = MagicMock()
        s.id = stage_id
        s.name = name
        s.deleted_at = None
        return s

    def _make_pipeline(self, stages: list[MagicMock]) -> MagicMock:
        p = MagicMock()
        p.stages = stages
        return p

    async def _run_with_mocks(
        self,
        session: AsyncMock,
        defn: ReportDefinition,
        *,
        raw_rows: list[AggRow],
        raw_totals: AggTotals,
        pipelines: list[MagicMock] | None = None,
        owner_name: str = "Alice Smith",
    ) -> ReportRunOut:
        """Run the service with all external dependencies mocked."""
        redis = AsyncMock()
        redis.get = AsyncMock(return_value=None)
        redis.setex = AsyncMock()

        ws_svc = AsyncMock()
        ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=("UTC", "USD"))

        deal_svc = AsyncMock()
        deal_svc.aggregate = AsyncMock(return_value=(raw_rows, raw_totals))

        pipeline_svc = AsyncMock()
        pipeline_svc.list = AsyncMock(return_value=pipelines or [])

        auth_svc = AsyncMock()
        auth_svc.get_user_full_name = AsyncMock(return_value=owner_name)

        svc = ReportService(session)

        with (
            patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
            patch("app.modules.report.service.DealService", return_value=deal_svc),
            patch("app.modules.report.service.PipelineService", return_value=pipeline_svc),
            patch("app.modules.report.service.AuthService", return_value=auth_svc),
        ):
            return await svc.run(defn, WS_ID, redis=redis, report_id=REPORT_ID)

    @pytest.mark.asyncio
    async def test_owner_id_resolved_to_display_name(self, session: AsyncMock) -> None:
        """Owner UUID strings in dimension_values must be replaced with full_name."""
        owner_uid = uuid.uuid7()
        raw_rows = [
            AggRow(dimension_values={"owner": str(owner_uid)}, measure_values={"count": 5}),
        ]
        defn = _make_defn(dimensions=[Dimension.owner])

        result = await self._run_with_mocks(
            session,
            defn,
            raw_rows=raw_rows,
            raw_totals=AggTotals(totals={"count": 5}),
            owner_name="Alice Smith",
        )

        assert result.rows[0].dimension_values["owner"] == "Alice Smith"

    @pytest.mark.asyncio
    async def test_stage_id_resolved_to_stage_name(self, session: AsyncMock) -> None:
        """Stage UUID strings in dimension_values must be replaced with stage.name."""
        stage_uid = uuid.uuid7()
        raw_rows = [
            AggRow(
                dimension_values={"stage": str(stage_uid)},
                measure_values={"count": 3},
            ),
        ]
        pipeline = self._make_pipeline([self._make_stage(stage_uid, "Proposal")])
        defn = _make_defn(dimensions=[Dimension.stage])

        result = await self._run_with_mocks(
            session,
            defn,
            raw_rows=raw_rows,
            raw_totals=AggTotals(totals={"count": 3}),
            pipelines=[pipeline],
        )

        assert result.rows[0].dimension_values["stage"] == "Proposal"

    @pytest.mark.asyncio
    async def test_unknown_stage_id_falls_back_to_uuid_string(
        self, session: AsyncMock
    ) -> None:
        """Stage id not in stage_name_map must fall back to the UUID string."""
        unknown_uid = uuid.uuid7()
        raw_rows = [
            AggRow(
                dimension_values={"stage": str(unknown_uid)},
                measure_values={"count": 1},
            ),
        ]
        defn = _make_defn(dimensions=[Dimension.stage])

        result = await self._run_with_mocks(
            session,
            defn,
            raw_rows=raw_rows,
            raw_totals=AggTotals(totals={"count": 1}),
            pipelines=[],  # empty → stage_name_map is empty
        )

        # Falls back to the raw UUID string
        assert result.rows[0].dimension_values["stage"] == str(unknown_uid)

    @pytest.mark.asyncio
    async def test_unknown_owner_id_falls_back_to_uuid_string(
        self, session: AsyncMock
    ) -> None:
        """Owner id with no matching user falls back to the UUID string."""
        orphan_uid = uuid.uuid7()
        raw_rows = [
            AggRow(
                dimension_values={"owner": str(orphan_uid)},
                measure_values={"count": 2},
            ),
        ]
        defn = _make_defn(dimensions=[Dimension.owner])

        redis = AsyncMock()
        redis.get = AsyncMock(return_value=None)
        redis.setex = AsyncMock()

        ws_svc = AsyncMock()
        ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=("UTC", "USD"))

        deal_svc = AsyncMock()
        deal_svc.aggregate = AsyncMock(
            return_value=(raw_rows, AggTotals(totals={"count": 2}))
        )

        pipeline_svc = AsyncMock()
        pipeline_svc.list = AsyncMock(return_value=[])

        # get_user_full_name returns None (user not found)
        auth_svc = AsyncMock()
        auth_svc.get_user_full_name = AsyncMock(return_value=None)

        svc = ReportService(session)

        with (
            patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
            patch("app.modules.report.service.DealService", return_value=deal_svc),
            patch("app.modules.report.service.PipelineService", return_value=pipeline_svc),
            patch("app.modules.report.service.AuthService", return_value=auth_svc),
        ):
            result = await svc.run(defn, WS_ID, redis=redis)

        assert result.rows[0].dimension_values["owner"] == str(orphan_uid)

    @pytest.mark.asyncio
    async def test_non_id_dimensions_not_changed(self, session: AsyncMock) -> None:
        """Source/priority/status/kind/date_period values must pass through unchanged."""
        raw_rows = [
            AggRow(
                dimension_values={"source": "website"},
                measure_values={"count": 7},
            ),
        ]
        defn = _make_defn(
            kind=ReportKind.lead,
            dimensions=[Dimension.source],
        )

        redis = AsyncMock()
        redis.get = AsyncMock(return_value=None)
        redis.setex = AsyncMock()

        ws_svc = AsyncMock()
        ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=("UTC", "USD"))

        lead_svc = AsyncMock()
        lead_svc.aggregate = AsyncMock(
            return_value=(raw_rows, AggTotals(totals={"count": 7}))
        )

        pipeline_svc = AsyncMock()
        pipeline_svc.list = AsyncMock(return_value=[])

        auth_svc = AsyncMock()

        svc = ReportService(session)

        with (
            patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
            patch("app.modules.report.service.LeadService", return_value=lead_svc),
            patch("app.modules.report.service.PipelineService", return_value=pipeline_svc),
            patch("app.modules.report.service.AuthService", return_value=auth_svc),
        ):
            result = await svc.run(defn, WS_ID, redis=redis)

        # "source" is a plain string — must not be modified
        assert result.rows[0].dimension_values["source"] == "website"

    @pytest.mark.asyncio
    async def test_measure_values_unchanged_after_label_resolution(
        self, session: AsyncMock
    ) -> None:
        """Measure values must not be altered by label resolution."""
        owner_uid = uuid.uuid7()
        raw_rows = [
            AggRow(
                dimension_values={"owner": str(owner_uid)},
                measure_values={"count": 42, "sum_amount": 500000},
            ),
        ]
        defn = _make_defn(
            dimensions=[Dimension.owner],
            measures=[Measure.count, Measure.sum_amount],
        )

        result = await self._run_with_mocks(
            session,
            defn,
            raw_rows=raw_rows,
            raw_totals=AggTotals(totals={"count": 42, "sum_amount": 500000}),
            owner_name="Bob",
        )

        assert result.rows[0].measure_values["count"] == 42
        assert result.rows[0].measure_values["sum_amount"] == 500000


# ===========================================================================
# C. Redis cache — hit/miss semantics
# ===========================================================================


class TestRunCache:
    """Test that run() correctly uses Redis as a 5-minute result cache."""

    @pytest.fixture
    def session(self) -> AsyncMock:
        return AsyncMock()

    def _make_redis(self, *, cached: bytes | None = None) -> AsyncMock:
        redis = AsyncMock()
        redis.get = AsyncMock(return_value=cached)
        redis.setex = AsyncMock()
        return redis

    async def _run(
        self,
        session: AsyncMock,
        defn: ReportDefinition,
        redis: AsyncMock,
        report_id: uuid.UUID | None = None,
    ) -> ReportRunOut:
        ws_svc = AsyncMock()
        ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=("UTC", "USD"))

        deal_svc = AsyncMock()
        deal_svc.aggregate = AsyncMock(
            return_value=(
                [AggRow(dimension_values={"owner": "Alice"}, measure_values={"count": 3})],
                AggTotals(totals={"count": 3}),
            )
        )

        pipeline_svc = AsyncMock()
        pipeline_svc.list = AsyncMock(return_value=[])

        auth_svc = AsyncMock()
        auth_svc.get_user_full_name = AsyncMock(return_value="Alice")

        svc = ReportService(session)

        with (
            patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
            patch("app.modules.report.service.DealService", return_value=deal_svc),
            patch("app.modules.report.service.PipelineService", return_value=pipeline_svc),
            patch("app.modules.report.service.AuthService", return_value=auth_svc),
        ):
            return await svc.run(defn, WS_ID, redis=redis, report_id=report_id)

    @pytest.mark.asyncio
    async def test_cache_miss_calls_aggregation_and_stores_result(
        self, session: AsyncMock
    ) -> None:
        """On cache miss, run() calls run_aggregation and calls redis.setex."""
        defn = _make_defn()
        redis = self._make_redis(cached=None)

        result = await self._run(session, defn, redis)

        redis.get.assert_awaited_once()
        redis.setex.assert_awaited_once()
        # Verify TTL is 300 seconds
        call_args = redis.setex.call_args
        assert call_args.args[1] == _CACHE_TTL or call_args[0][1] == _CACHE_TTL

    @pytest.mark.asyncio
    async def test_cache_hit_returns_immediately_without_aggregation(
        self, session: AsyncMock
    ) -> None:
        """On cache hit, run() returns the cached result without calling aggregation."""
        defn = _make_defn()
        # Prepare a valid cached ReportRunOut serialized as JSON bytes
        cached_result = ReportRunOut(
            rows=[AggRow(dimension_values={"owner": "cached"}, measure_values={"count": 99})],
            totals=AggTotals(totals={"count": 99}),
        )
        cached_bytes = json.dumps(cached_result.model_dump(mode="json")).encode()

        redis = self._make_redis(cached=cached_bytes)

        ws_svc = AsyncMock()
        deal_svc = AsyncMock()
        deal_svc.aggregate = AsyncMock()

        svc = ReportService(session)

        with (
            patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
            patch("app.modules.report.service.DealService", return_value=deal_svc),
        ):
            result = await svc.run(defn, WS_ID, redis=redis, report_id=REPORT_ID)

        # Cache hit → aggregation must not be called
        deal_svc.aggregate.assert_not_called()
        # Must not store anything (already cached)
        redis.setex.assert_not_called()
        # Result comes from cache
        assert result.rows[0].dimension_values["owner"] == "cached"
        assert result.rows[0].measure_values["count"] == 99

    @pytest.mark.asyncio
    async def test_cache_key_uses_report_id_when_provided(
        self, session: AsyncMock
    ) -> None:
        """Cache key must embed the report_id when provided."""
        defn = _make_defn()
        redis = self._make_redis(cached=None)
        rid = uuid.uuid7()

        await self._run(session, defn, redis, report_id=rid)

        called_key: str = redis.get.call_args.args[0]
        assert f"report:run:{WS_ID}:{rid}:" in called_key

    @pytest.mark.asyncio
    async def test_cache_key_uses_adhoc_when_no_report_id(
        self, session: AsyncMock
    ) -> None:
        """Cache key must use 'adhoc' when report_id is None."""
        defn = _make_defn()
        redis = self._make_redis(cached=None)

        await self._run(session, defn, redis, report_id=None)

        called_key: str = redis.get.call_args.args[0]
        assert f"report:run:{WS_ID}:adhoc:" in called_key

    @pytest.mark.asyncio
    async def test_different_definition_produces_different_cache_key(
        self, session: AsyncMock
    ) -> None:
        """Two definitions that differ must produce different cache keys (cache miss)."""
        defn_a = ReportDefinition(
            kind=ReportKind.deal,
            dimensions=[Dimension.owner],
            measures=[Measure.count],
        )
        defn_b = ReportDefinition(
            kind=ReportKind.deal,
            dimensions=[Dimension.source],
            measures=[Measure.count],
        )

        canon_a = json.dumps(defn_a.model_dump(mode="json"), sort_keys=True)
        canon_b = json.dumps(defn_b.model_dump(mode="json"), sort_keys=True)
        key_a = _report_cache_key(WS_ID, REPORT_ID, canon_a)
        key_b = _report_cache_key(WS_ID, REPORT_ID, canon_b)

        assert key_a != key_b

    @pytest.mark.asyncio
    async def test_identical_definition_produces_identical_cache_key(
        self, session: AsyncMock
    ) -> None:
        """Two identical definitions must produce the same cache key (cache hit)."""
        defn = ReportDefinition(
            kind=ReportKind.deal,
            dimensions=[Dimension.owner],
            measures=[Measure.count],
        )
        canon = json.dumps(defn.model_dump(mode="json"), sort_keys=True)
        key_1 = _report_cache_key(WS_ID, REPORT_ID, canon)
        key_2 = _report_cache_key(WS_ID, REPORT_ID, canon)

        assert key_1 == key_2

    def test_cache_key_format(self) -> None:
        """Cache key must match the documented format exactly."""
        ws_id = uuid.uuid7()
        rid = uuid.uuid7()
        canon = '{"kind": "deal"}'
        expected_hash = hashlib.sha256(canon.encode()).hexdigest()
        key = _report_cache_key(ws_id, rid, canon)
        assert key == f"report:run:{ws_id}:{rid}:{expected_hash}"

    def test_cache_ttl_is_300(self) -> None:
        """_CACHE_TTL must be 300 seconds (5 minutes)."""
        assert _CACHE_TTL == 300


# ===========================================================================
# D. render_report_csv — header + rows + column order
# ===========================================================================


class TestRenderReportCsv:
    """Unit tests for the module-level render_report_csv() helper."""

    def _parse_csv(self, data: bytes) -> list[list[str]]:
        import csv
        import io

        text = data.decode("utf-8")
        reader = csv.reader(io.StringIO(text))
        return [row for row in reader if row]

    def test_header_row_dimensions_first_then_measures(self) -> None:
        """Header must list dimension columns then measure columns."""
        result = ReportRunOut(
            rows=[
                AggRow(
                    dimension_values={"owner": "Alice", "stage": "Proposal"},
                    measure_values={"count": 3, "sum_amount": 15000},
                )
            ],
            totals=AggTotals(totals={"count": 3, "sum_amount": 15000}),
        )

        csv_bytes = render_report_csv(result)
        rows = self._parse_csv(csv_bytes)

        assert rows[0] == ["owner", "stage", "count", "sum_amount"]

    def test_data_rows_contain_correct_values(self) -> None:
        """Each AggRow must produce a data row with the correct cell values."""
        result = ReportRunOut(
            rows=[
                AggRow(
                    dimension_values={"owner": "Alice"},
                    measure_values={"count": 5},
                ),
                AggRow(
                    dimension_values={"owner": "Bob"},
                    measure_values={"count": 2},
                ),
            ],
            totals=AggTotals(totals={"count": 7}),
        )

        csv_bytes = render_report_csv(result)
        rows = self._parse_csv(csv_bytes)

        # rows[0] = header, rows[1] = Alice, rows[2] = Bob, rows[3] = totals
        assert rows[1] == ["Alice", "5"]
        assert rows[2] == ["Bob", "2"]

    def test_totals_row_appended_at_end(self) -> None:
        """The final row must contain the grand totals for measure columns."""
        result = ReportRunOut(
            rows=[
                AggRow(
                    dimension_values={"owner": "Alice"},
                    measure_values={"count": 5},
                )
            ],
            totals=AggTotals(totals={"count": 5}),
        )

        csv_bytes = render_report_csv(result)
        rows = self._parse_csv(csv_bytes)

        # header + 1 data row + 1 totals row = 3 rows
        assert len(rows) == 3
        # Totals row: empty for dim columns, total value for measure columns
        assert rows[2] == ["", "5"]

    def test_column_order_matches_definition_insertion_order(self) -> None:
        """Columns must follow the insertion order of dimension_values/measure_values dicts."""
        result = ReportRunOut(
            rows=[
                AggRow(
                    # Deliberately ordered: stage before owner
                    dimension_values={"stage": "Proposal", "owner": "Alice"},
                    measure_values={"sum_amount": 10000, "count": 1},
                )
            ],
            totals=AggTotals(totals={"sum_amount": 10000, "count": 1}),
        )

        csv_bytes = render_report_csv(result)
        rows = self._parse_csv(csv_bytes)

        # Column order must be: stage, owner, sum_amount, count
        assert rows[0] == ["stage", "owner", "sum_amount", "count"]
        assert rows[1] == ["Proposal", "Alice", "10000", "1"]

    def test_empty_rows_produces_header_only(self) -> None:
        """When result.rows is empty, the CSV must contain only the header row."""
        result = ReportRunOut(
            rows=[],
            totals=AggTotals(totals={"count": 0}),
        )

        csv_bytes = render_report_csv(result)
        rows = self._parse_csv(csv_bytes)

        # Empty rows → totals row derives meas_keys from totals; dim_keys = []
        # Header should have just the measure keys from totals
        assert rows[0] == ["count"]
        # No data rows — only header
        assert len(rows) == 1

    def test_returns_utf8_bytes(self) -> None:
        """render_report_csv must return bytes (not str)."""
        result = ReportRunOut(
            rows=[AggRow(dimension_values={"owner": "Alice"}, measure_values={"count": 1})],
            totals=AggTotals(totals={"count": 1}),
        )
        assert isinstance(render_report_csv(result), bytes)

    def test_multiple_rows_one_per_agg_row(self) -> None:
        """Number of data rows in CSV must equal len(result.rows)."""
        n = 5
        rows_data = [
            AggRow(
                dimension_values={"owner": f"User{i}"},
                measure_values={"count": i},
            )
            for i in range(n)
        ]
        result = ReportRunOut(
            rows=rows_data,
            totals=AggTotals(totals={"count": sum(range(n))}),
        )

        csv_bytes = render_report_csv(result)
        parsed = self._parse_csv(csv_bytes)

        # header + n data rows + 1 totals row
        assert len(parsed) == n + 2


# ===========================================================================
# E. ReportService CRUD orchestration (service-layer unit tests)
# ===========================================================================


class TestReportServiceCrud:
    """Test that CRUD methods on ReportService delegate correctly to the repo."""

    @pytest.fixture
    def session(self) -> AsyncMock:
        return AsyncMock()

    @pytest.fixture
    def stub_report(self) -> MagicMock:
        return _make_report()

    @pytest.mark.asyncio
    async def test_create_report_delegates_to_repo(
        self, session: AsyncMock
    ) -> None:
        """create_report() must call repo.create with the right kwargs."""
        svc = ReportService(session)
        defn = _make_defn()

        mock_repo = AsyncMock()
        mock_report = _make_report()
        mock_repo.create = AsyncMock(return_value=mock_report)

        with patch.object(svc, "_repo", mock_repo):
            result = await svc.create_report(
                organization_id=ORG_ID,
                workspace_id=WS_ID,
                owner_user_id=OWNER_ID,
                name="Test",
                definition=defn,
                visibility="private",
            )

        mock_repo.create.assert_awaited_once()
        assert result is mock_report

    @pytest.mark.asyncio
    async def test_create_report_no_name_auto_generates_via_workspace_service(
        self, session: AsyncMock
    ) -> None:
        """name=None must resolve the workspace via WorkspaceService and
        auto-generate the name with build_report_name(); the resolved name
        is what gets passed to repo.create()."""
        svc = ReportService(session)
        defn = _make_defn(
            kind=ReportKind.deal,
        )
        defn = defn.model_copy(
            update={
                "date_from": datetime.date(2026, 6, 1),
                "date_to": datetime.date(2026, 6, 30),
            }
        )

        mock_repo = AsyncMock()
        mock_report = _make_report()
        mock_repo.create = AsyncMock(return_value=mock_report)

        mock_workspace = MagicMock()
        mock_workspace.name = "Acme Sales"
        mock_ws_svc = AsyncMock()
        mock_ws_svc.get_workspace = AsyncMock(return_value=mock_workspace)

        with (
            patch.object(svc, "_repo", mock_repo),
            patch(
                "app.modules.report.service.WorkspaceService",
                return_value=mock_ws_svc,
            ),
        ):
            await svc.create_report(
                organization_id=ORG_ID,
                workspace_id=WS_ID,
                owner_user_id=OWNER_ID,
                name=None,
                definition=defn,
                visibility="workspace",
                owner_name="Sarwar Alam",
            )

        mock_ws_svc.get_workspace.assert_awaited_once_with(
            WS_ID, organization_id=ORG_ID
        )
        mock_repo.create.assert_awaited_once()
        called_kwargs = mock_repo.create.call_args.kwargs
        assert called_kwargs["name"] == "Acme Sales — Deals (Jun 1–30, 2026)"

    @pytest.mark.asyncio
    async def test_create_report_blank_name_treated_as_none(
        self, session: AsyncMock
    ) -> None:
        """A whitespace-only name must trigger auto-generation, same as None."""
        svc = ReportService(session)
        defn = _make_defn(kind=ReportKind.task)

        mock_repo = AsyncMock()
        mock_repo.create = AsyncMock(return_value=_make_report())

        mock_workspace = MagicMock()
        mock_workspace.name = "Acme Sales"
        mock_ws_svc = AsyncMock()
        mock_ws_svc.get_workspace = AsyncMock(return_value=mock_workspace)

        with (
            patch.object(svc, "_repo", mock_repo),
            patch(
                "app.modules.report.service.WorkspaceService",
                return_value=mock_ws_svc,
            ),
        ):
            await svc.create_report(
                organization_id=ORG_ID,
                workspace_id=WS_ID,
                owner_user_id=OWNER_ID,
                name="   ",
                definition=defn,
                visibility="workspace",
                owner_name="Sarwar Alam",
            )

        mock_ws_svc.get_workspace.assert_awaited_once()
        called_kwargs = mock_repo.create.call_args.kwargs
        assert called_kwargs["name"] == "Acme Sales — Tasks (All time)"

    @pytest.mark.asyncio
    async def test_create_report_private_visibility_appends_owner_name(
        self, session: AsyncMock
    ) -> None:
        """Auto-generated name for a private report appends owner_name."""
        svc = ReportService(session)
        defn = _make_defn(kind=ReportKind.lead)

        mock_repo = AsyncMock()
        mock_repo.create = AsyncMock(return_value=_make_report())

        mock_workspace = MagicMock()
        mock_workspace.name = "Acme Sales"
        mock_ws_svc = AsyncMock()
        mock_ws_svc.get_workspace = AsyncMock(return_value=mock_workspace)

        with (
            patch.object(svc, "_repo", mock_repo),
            patch(
                "app.modules.report.service.WorkspaceService",
                return_value=mock_ws_svc,
            ),
        ):
            await svc.create_report(
                organization_id=ORG_ID,
                workspace_id=WS_ID,
                owner_user_id=OWNER_ID,
                name=None,
                definition=defn,
                visibility="private",
                owner_name="Sarwar Alam",
            )

        called_kwargs = mock_repo.create.call_args.kwargs
        assert called_kwargs["name"] == "Acme Sales — Leads (All time) · Sarwar Alam"

    @pytest.mark.asyncio
    async def test_create_report_provided_name_skips_workspace_lookup(
        self, session: AsyncMock
    ) -> None:
        """A non-blank provided name must be used verbatim (stripped) and
        must NOT trigger a WorkspaceService lookup."""
        svc = ReportService(session)
        defn = _make_defn()

        mock_repo = AsyncMock()
        mock_repo.create = AsyncMock(return_value=_make_report())

        with (
            patch.object(svc, "_repo", mock_repo),
            patch("app.modules.report.service.WorkspaceService") as MockWsSvc,
        ):
            await svc.create_report(
                organization_id=ORG_ID,
                workspace_id=WS_ID,
                owner_user_id=OWNER_ID,
                name="  My Custom Report Name  ",
                definition=defn,
                visibility="private",
            )

        MockWsSvc.assert_not_called()
        called_kwargs = mock_repo.create.call_args.kwargs
        assert called_kwargs["name"] == "My Custom Report Name"

    @pytest.mark.asyncio
    async def test_get_report_raises_404_when_not_found(
        self, session: AsyncMock
    ) -> None:
        """get_report raises AppError(E_NOT_FOUND) when repo returns None."""
        svc = ReportService(session)

        mock_repo = AsyncMock()
        mock_repo.get_by_id = AsyncMock(return_value=None)

        with patch.object(svc, "_repo", mock_repo):
            with pytest.raises(AppError) as exc_info:
                await svc.get_report(REPORT_ID, workspace_id=WS_ID)

        assert exc_info.value.code == "E_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_get_report_returns_report_when_found(
        self, session: AsyncMock, stub_report: MagicMock
    ) -> None:
        """get_report returns the report when repo returns one."""
        svc = ReportService(session)

        mock_repo = AsyncMock()
        mock_repo.get_by_id = AsyncMock(return_value=stub_report)

        with patch.object(svc, "_repo", mock_repo):
            result = await svc.get_report(REPORT_ID, workspace_id=WS_ID)

        assert result is stub_report

    @pytest.mark.asyncio
    async def test_list_reports_delegates_to_repo(
        self, session: AsyncMock, stub_report: MagicMock
    ) -> None:
        """list_reports() must call repo.list and pass through its result."""
        svc = ReportService(session)

        mock_repo = AsyncMock()
        mock_repo.list = AsyncMock(return_value=([stub_report], 1))

        with patch.object(svc, "_repo", mock_repo):
            rows, total = await svc.list_reports(workspace_id=WS_ID)

        assert rows == [stub_report]
        assert total == 1

    @pytest.mark.asyncio
    async def test_update_report_delegates_to_repo(
        self, session: AsyncMock, stub_report: MagicMock
    ) -> None:
        """update_report() must call repo.get_by_id then repo.update."""
        svc = ReportService(session)

        mock_repo = AsyncMock()
        mock_repo.get_by_id = AsyncMock(return_value=stub_report)
        mock_repo.update = AsyncMock(return_value=stub_report)

        with patch.object(svc, "_repo", mock_repo):
            result = await svc.update_report(REPORT_ID, workspace_id=WS_ID, name="New Name")

        mock_repo.update.assert_awaited_once()
        assert result is stub_report

    @pytest.mark.asyncio
    async def test_delete_report_calls_soft_delete(
        self, session: AsyncMock, stub_report: MagicMock
    ) -> None:
        """delete_report() must call repo.soft_delete (never hard-delete)."""
        svc = ReportService(session)

        mock_repo = AsyncMock()
        mock_repo.get_by_id = AsyncMock(return_value=stub_report)
        mock_repo.soft_delete = AsyncMock()

        with patch.object(svc, "_repo", mock_repo):
            await svc.delete_report(REPORT_ID, workspace_id=WS_ID)

        mock_repo.soft_delete.assert_awaited_once_with(stub_report)

    @pytest.mark.asyncio
    async def test_delete_report_raises_404_for_missing(
        self, session: AsyncMock
    ) -> None:
        """delete_report() raises AppError(E_NOT_FOUND) for non-existent report."""
        svc = ReportService(session)

        mock_repo = AsyncMock()
        mock_repo.get_by_id = AsyncMock(return_value=None)

        with patch.object(svc, "_repo", mock_repo):
            with pytest.raises(AppError) as exc_info:
                await svc.delete_report(REPORT_ID, workspace_id=WS_ID)

        assert exc_info.value.code == "E_NOT_FOUND"
