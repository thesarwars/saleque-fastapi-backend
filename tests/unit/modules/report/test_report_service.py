"""Unit tests for ReportService.run_aggregation() — EPIC-21, STORY-074 T5.

Tests cover:
  1.  deal kind → DealService.aggregate() called with (spec, ws_tz=tz_str).
  2.  lead kind → LeadService.aggregate() called.
  3.  task kind → TaskService.aggregate() called.
  4.  activity kind → ActivityService.aggregate() called.
  5.  workspace_id is stamped onto spec before dispatch.
  6.  ws_tz from WorkspaceService is passed to the owning service.
  7.  Non-default timezone propagated correctly.
  8.  WorkspaceService returns "UTC" fallback when workspace not found.
  9.  No other-module models imported by report/service.py (AST guard).
 10.  No other-module repos imported by report/service.py (AST guard).
 11.  No direct session.execute calls in the service (orchestration-only).
 12.  Returned (rows, totals) come directly from the owning service stub.

All four owning services and WorkspaceService are mocked — no DB required.
UUIDs are always uuid.uuid7() per project convention.
"""

from __future__ import annotations

import ast
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.core.schemas import (
    AggRow,
    AggTotals,
    Dimension,
    Measure,
    PeriodBucket,
    ReportKind,
)
from app.modules.report.schemas import ReportDefinition
from app.modules.report.service import ReportService

# ---------------------------------------------------------------------------
# Shared test UUIDs (UUIDv7 per project convention)
# ---------------------------------------------------------------------------

WS_ID = uuid.uuid7()
USER_ID = uuid.uuid7()

# ---------------------------------------------------------------------------
# Canonical stub return values
# ---------------------------------------------------------------------------

_STUB_ROWS = [
    AggRow(dimension_values={"owner": str(uuid.uuid7())}, measure_values={"count": 3}),
    AggRow(dimension_values={"owner": str(uuid.uuid7())}, measure_values={"count": 7}),
]
_STUB_TOTALS = AggTotals(totals={"count": 10})

# ---------------------------------------------------------------------------
# Helper: build a ReportDefinition for a given kind
# ---------------------------------------------------------------------------


def _defn(
    kind: ReportKind,
    dimensions: list[Dimension] | None = None,
    measures: list[Measure] | None = None,
    *,
    period_bucket: PeriodBucket | None = None,
) -> ReportDefinition:
    return ReportDefinition(
        kind=kind,
        dimensions=dimensions or [Dimension.owner],
        measures=measures or [Measure.count],
        period_bucket=period_bucket,
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


# ---------------------------------------------------------------------------
# Helper: run run_aggregation with all owning services mocked
# ---------------------------------------------------------------------------


async def _run(
    session: AsyncMock,
    defn: ReportDefinition,
    *,
    timezone: str = "UTC",
    stub_rows: list[AggRow] | None = None,
    stub_totals: AggTotals | None = None,
    workspace_id: uuid.UUID | None = None,
) -> tuple[list[AggRow], AggTotals]:
    """Call ReportService.run_aggregation with all sub-services patched."""
    rows = stub_rows if stub_rows is not None else _STUB_ROWS
    totals = stub_totals if stub_totals is not None else _STUB_TOTALS
    ws_id = workspace_id or WS_ID

    ws_svc = AsyncMock()
    ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=(timezone, "USD"))

    deal_svc = AsyncMock()
    deal_svc.aggregate = AsyncMock(return_value=(rows, totals))

    lead_svc = AsyncMock()
    lead_svc.aggregate = AsyncMock(return_value=(rows, totals))

    task_svc = AsyncMock()
    task_svc.aggregate = AsyncMock(return_value=(rows, totals))

    activity_svc = AsyncMock()
    activity_svc.aggregate = AsyncMock(return_value=(rows, totals))

    svc = ReportService(session)

    with (
        patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
        patch("app.modules.report.service.DealService", return_value=deal_svc),
        patch("app.modules.report.service.LeadService", return_value=lead_svc),
        patch("app.modules.report.service.TaskService", return_value=task_svc),
        patch("app.modules.report.service.ActivityService", return_value=activity_svc),
    ):
        result_rows, result_totals = await svc.run_aggregation(defn, ws_id)

    return result_rows, result_totals


async def _run_with_stubs(
    session: AsyncMock,
    defn: ReportDefinition,
    *,
    timezone: str = "UTC",
    workspace_id: uuid.UUID | None = None,
) -> tuple[
    list[AggRow],
    AggTotals,
    AsyncMock,  # ws_svc
    AsyncMock,  # deal_svc
    AsyncMock,  # lead_svc
    AsyncMock,  # task_svc
    AsyncMock,  # activity_svc
]:
    """Like _run but also returns the stub service mocks for call-count checks."""
    ws_id = workspace_id or WS_ID

    ws_svc = AsyncMock()
    ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=(timezone, "USD"))

    deal_svc = AsyncMock()
    deal_svc.aggregate = AsyncMock(return_value=(_STUB_ROWS, _STUB_TOTALS))

    lead_svc = AsyncMock()
    lead_svc.aggregate = AsyncMock(return_value=(_STUB_ROWS, _STUB_TOTALS))

    task_svc = AsyncMock()
    task_svc.aggregate = AsyncMock(return_value=(_STUB_ROWS, _STUB_TOTALS))

    activity_svc = AsyncMock()
    activity_svc.aggregate = AsyncMock(return_value=(_STUB_ROWS, _STUB_TOTALS))

    svc = ReportService(session)

    with (
        patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
        patch("app.modules.report.service.DealService", return_value=deal_svc),
        patch("app.modules.report.service.LeadService", return_value=lead_svc),
        patch("app.modules.report.service.TaskService", return_value=task_svc),
        patch("app.modules.report.service.ActivityService", return_value=activity_svc),
    ):
        result_rows, result_totals = await svc.run_aggregation(defn, ws_id)

    return result_rows, result_totals, ws_svc, deal_svc, lead_svc, task_svc, activity_svc


# ===========================================================================
# 1. deal kind → DealService.aggregate() called
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_deal_calls_deal_service(mock_session: AsyncMock) -> None:
    defn = _defn(ReportKind.deal)
    rows, totals, ws_svc, deal_svc, lead_svc, task_svc, activity_svc = (
        await _run_with_stubs(mock_session, defn)
    )

    deal_svc.aggregate.assert_awaited_once()
    lead_svc.aggregate.assert_not_called()
    task_svc.aggregate.assert_not_called()
    activity_svc.aggregate.assert_not_called()


# ===========================================================================
# 2. lead kind → LeadService.aggregate() called
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_lead_calls_lead_service(mock_session: AsyncMock) -> None:
    defn = _defn(ReportKind.lead)
    _, _, _, deal_svc, lead_svc, task_svc, activity_svc = (
        await _run_with_stubs(mock_session, defn)
    )

    lead_svc.aggregate.assert_awaited_once()
    deal_svc.aggregate.assert_not_called()
    task_svc.aggregate.assert_not_called()
    activity_svc.aggregate.assert_not_called()


# ===========================================================================
# 3. task kind → TaskService.aggregate() called
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_task_calls_task_service(mock_session: AsyncMock) -> None:
    defn = _defn(ReportKind.task)
    _, _, _, deal_svc, lead_svc, task_svc, activity_svc = (
        await _run_with_stubs(mock_session, defn)
    )

    task_svc.aggregate.assert_awaited_once()
    deal_svc.aggregate.assert_not_called()
    lead_svc.aggregate.assert_not_called()
    activity_svc.aggregate.assert_not_called()


# ===========================================================================
# 4. activity kind → ActivityService.aggregate() called
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_activity_calls_activity_service(mock_session: AsyncMock) -> None:
    defn = _defn(ReportKind.activity, dimensions=[Dimension.kind])
    _, _, _, deal_svc, lead_svc, task_svc, activity_svc = (
        await _run_with_stubs(mock_session, defn)
    )

    activity_svc.aggregate.assert_awaited_once()
    deal_svc.aggregate.assert_not_called()
    lead_svc.aggregate.assert_not_called()
    task_svc.aggregate.assert_not_called()


# ===========================================================================
# 5. workspace_id is stamped onto spec before dispatch
# ===========================================================================


@pytest.mark.asyncio
async def test_workspace_id_stamped_on_spec(mock_session: AsyncMock) -> None:
    """The spec passed to the owning service must have workspace_id set."""
    ws_id = uuid.uuid7()
    captured_spec: list = []

    ws_svc = AsyncMock()
    ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=("UTC", "USD"))

    deal_svc = AsyncMock()

    async def _capture_aggregate(spec, *, ws_tz="UTC"):
        captured_spec.append(spec)
        return (_STUB_ROWS, _STUB_TOTALS)

    deal_svc.aggregate = _capture_aggregate

    svc = ReportService(mock_session)
    defn = _defn(ReportKind.deal)

    with (
        patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
        patch("app.modules.report.service.DealService", return_value=deal_svc),
    ):
        await svc.run_aggregation(defn, ws_id)

    assert len(captured_spec) == 1
    assert captured_spec[0].workspace_id == str(ws_id)


# ===========================================================================
# 6. ws_tz from WorkspaceService is forwarded to the owning service
# ===========================================================================


@pytest.mark.asyncio
async def test_ws_tz_passed_to_deal_service(mock_session: AsyncMock) -> None:
    """The tz_str resolved from WorkspaceService is passed as ws_tz kwarg."""
    captured_kwargs: list[dict] = []

    ws_svc = AsyncMock()
    ws_svc.get_workspace_timezone_currency = AsyncMock(
        return_value=("America/Chicago", "USD")
    )

    deal_svc = AsyncMock()

    async def _capture(spec, *, ws_tz="UTC"):
        captured_kwargs.append({"ws_tz": ws_tz})
        return (_STUB_ROWS, _STUB_TOTALS)

    deal_svc.aggregate = _capture

    svc = ReportService(mock_session)
    defn = _defn(ReportKind.deal)

    with (
        patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
        patch("app.modules.report.service.DealService", return_value=deal_svc),
    ):
        await svc.run_aggregation(defn, WS_ID)

    assert captured_kwargs[0]["ws_tz"] == "America/Chicago"


# ===========================================================================
# 7. Non-default timezone propagated for each kind
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,dim",
    [
        (ReportKind.lead, Dimension.owner),
        (ReportKind.task, Dimension.owner),
        (ReportKind.activity, Dimension.kind),
    ],
)
async def test_ws_tz_propagated_all_kinds(
    mock_session: AsyncMock,
    kind: ReportKind,
    dim: Dimension,
) -> None:
    """Each kind receives the resolved ws_tz, not the default 'UTC'."""
    captured: list[str] = []
    tz_name = "Asia/Tokyo"

    ws_svc = AsyncMock()
    ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=(tz_name, "JPY"))

    owning_svc = AsyncMock()

    async def _capture(spec, *, ws_tz="UTC"):
        captured.append(ws_tz)
        return (_STUB_ROWS, _STUB_TOTALS)

    owning_svc.aggregate = _capture

    svc = ReportService(mock_session)
    defn = _defn(kind, dimensions=[dim])

    service_map = {
        ReportKind.lead: "LeadService",
        ReportKind.task: "TaskService",
        ReportKind.activity: "ActivityService",
    }
    target = f"app.modules.report.service.{service_map[kind]}"

    with (
        patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
        patch(target, return_value=owning_svc),
    ):
        await svc.run_aggregation(defn, WS_ID)

    assert captured == [tz_name]


# ===========================================================================
# 8. WorkspaceService "UTC" fallback when workspace not found
# ===========================================================================


@pytest.mark.asyncio
async def test_fallback_utc_when_workspace_not_found(mock_session: AsyncMock) -> None:
    """If WorkspaceService returns ('UTC', 'USD'), deal service gets ws_tz='UTC'."""
    captured: list[str] = []

    ws_svc = AsyncMock()
    ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=("UTC", "USD"))

    deal_svc = AsyncMock()

    async def _capture(spec, *, ws_tz="UTC"):
        captured.append(ws_tz)
        return (_STUB_ROWS, _STUB_TOTALS)

    deal_svc.aggregate = _capture

    svc = ReportService(mock_session)
    defn = _defn(ReportKind.deal)

    with (
        patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
        patch("app.modules.report.service.DealService", return_value=deal_svc),
    ):
        await svc.run_aggregation(defn, uuid.uuid7())

    assert captured == ["UTC"]


# ===========================================================================
# 9. AST guard: report/service.py imports no foreign module models
# ===========================================================================


def test_service_imports_no_foreign_models() -> None:
    """report/service.py must not import any foreign module's models.py."""
    service_path = (
        Path(__file__).parent.parent.parent.parent.parent
        / "app"
        / "modules"
        / "report"
        / "service.py"
    )
    source = service_path.read_text()
    tree = ast.parse(source)

    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and "app.modules." in node.module:
                parts = node.module.split(".")
                # Disallow app.modules.<any>.models (outside of report itself)
                if len(parts) >= 4 and parts[3] == "models" and parts[2] != "report":
                    violations.append(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if (
                    "app.modules." in alias.name
                    and ".models" in alias.name
                    and ".report.models" not in alias.name
                ):
                    violations.append(alias.name)

    assert violations == [], (
        f"report/service.py imports foreign module models: {violations}"
    )


# ===========================================================================
# 10. AST guard: report/service.py imports no foreign module repositories
# ===========================================================================


def test_service_imports_no_foreign_repos() -> None:
    """report/service.py must not import any foreign module's repository.py."""
    service_path = (
        Path(__file__).parent.parent.parent.parent.parent
        / "app"
        / "modules"
        / "report"
        / "service.py"
    )
    source = service_path.read_text()
    tree = ast.parse(source)

    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and "app.modules." in node.module:
                parts = node.module.split(".")
                # Disallow app.modules.<any>.repository (outside report's own)
                if (
                    len(parts) >= 4
                    and parts[3] == "repository"
                    and parts[2] != "report"
                ):
                    violations.append(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if (
                    "app.modules." in alias.name
                    and ".repository" in alias.name
                    and ".report.repository" not in alias.name
                ):
                    violations.append(alias.name)

    assert violations == [], (
        f"report/service.py imports foreign module repos: {violations}"
    )


# ===========================================================================
# 11. No direct session.execute calls (orchestration-only guard)
# ===========================================================================


@pytest.mark.asyncio
async def test_no_direct_session_execute(mock_session: AsyncMock) -> None:
    """run_aggregation must not call session.execute/add/flush directly."""
    defn = _defn(ReportKind.deal)

    ws_svc = AsyncMock()
    ws_svc.get_workspace_timezone_currency = AsyncMock(return_value=("UTC", "USD"))
    deal_svc = AsyncMock()
    deal_svc.aggregate = AsyncMock(return_value=(_STUB_ROWS, _STUB_TOTALS))

    svc = ReportService(mock_session)

    with (
        patch("app.modules.report.service.WorkspaceService", return_value=ws_svc),
        patch("app.modules.report.service.DealService", return_value=deal_svc),
    ):
        await svc.run_aggregation(defn, WS_ID)

    mock_session.execute.assert_not_called()
    mock_session.add.assert_not_called()
    mock_session.flush.assert_not_called()
    mock_session.commit.assert_not_called()


# ===========================================================================
# 12. Returned (rows, totals) come directly from the owning service stub
# ===========================================================================


@pytest.mark.asyncio
async def test_returned_rows_and_totals_from_stub(mock_session: AsyncMock) -> None:
    """run_aggregation returns exactly what the owning service's aggregate() returns."""
    custom_rows = [
        AggRow(dimension_values={"owner": "alice"}, measure_values={"count": 42}),
    ]
    custom_totals = AggTotals(totals={"count": 42})

    rows, totals = await _run(
        mock_session,
        _defn(ReportKind.deal),
        stub_rows=custom_rows,
        stub_totals=custom_totals,
    )

    assert len(rows) == 1
    assert rows[0].dimension_values["owner"] == "alice"
    assert rows[0].measure_values["count"] == 42
    assert totals.totals["count"] == 42


@pytest.mark.asyncio
async def test_returned_lead_rows(mock_session: AsyncMock) -> None:
    """Lead dispatch returns the stub rows unchanged."""
    custom_rows = [
        AggRow(dimension_values={"source": "website"}, measure_values={"count": 15}),
    ]
    rows, totals = await _run(
        mock_session,
        _defn(ReportKind.lead, dimensions=[Dimension.source]),
        stub_rows=custom_rows,
        stub_totals=AggTotals(totals={"count": 15}),
    )
    assert rows[0].dimension_values["source"] == "website"
    assert totals.totals["count"] == 15
