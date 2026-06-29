"""Report orchestration service — EPIC-21, STORY-074.

Pure orchestration: no SQL, no ORM models imported, no direct DB access.
All data is gathered by delegating to ReportRepository (for the reports
table only) and, where needed, injected module services.  SQL against
foreign-module tables is strictly forbidden inside this module.

Binding constraint
------------------
``AggregationSpec`` and its enums/result DTOs are defined in
``app/core/schemas.py``.  This module must not import from any foreign
module's ``.models`` or ``.repository``.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.schemas import AggRow, AggTotals, ReportKind
from app.modules.activity.service import ActivityService
from app.modules.deal.service import DealService
from app.modules.lead.service import LeadService
from app.modules.report.compiler import compile_definition
from app.modules.report.repository import ReportRepository
from app.modules.report.schemas import ReportDefinition
from app.modules.task.service import TaskService
from app.modules.workspace.service import WorkspaceService


class ReportService:
    """Orchestrate report CRUD and execution/preview.

    Rules (enforced by convention, guarded by tests):
    - No SQL or ORM access within this class.
    - No imports of any other module's ``models.py`` or ``repository.py``.
    - Business logic that requires data from foreign modules must call
      the relevant module's service, not its repository.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = ReportRepository(session)

    # ------------------------------------------------------------------
    # Report execution
    # ------------------------------------------------------------------

    async def run_aggregation(
        self,
        definition: ReportDefinition,
        workspace_id: uuid.UUID,
    ) -> tuple[list[AggRow], AggTotals]:
        """Compile the DSL, resolve workspace timezone, and dispatch to
        the correct owning module service.

        Steps
        -----
        1. Compile ``definition`` into a validated ``AggregationSpec``
           (raises ``pydantic.ValidationError`` for invalid combos).
        2. Stamp ``workspace_id`` onto the spec so the owning repo can
           apply the RLS boundary.
        3. Resolve the workspace timezone string via ``WorkspaceService``
           (no SQL in this class — the service encapsulates the query).
        4. Dispatch by ``spec.kind`` to the correct owning service's
           ``aggregate(spec, ws_tz=...)`` method.

        Returns
        -------
        tuple[list[AggRow], AggTotals]
            Raw aggregated rows and grand totals.  No label resolution
            (owner id→name, stage id→name) is performed here — that post-
            pass is T6's responsibility.  A clear seam exists: callers
            receive the raw (rows, totals) and may run label resolution
            before constructing the final ``ReportRunOut``.

        Raises
        ------
        pydantic.ValidationError
            When the DSL contains an invalid (kind, dimension, measure)
            combination or is missing ``period_bucket`` for ``date_period``.
        """
        # Step 1: compile DSL → validated AggregationSpec
        spec = compile_definition(definition)

        # Step 2: stamp the RLS workspace boundary onto the spec
        spec = spec.model_copy(update={"workspace_id": str(workspace_id)})

        # Step 3: resolve workspace timezone (delegates to WorkspaceService,
        # which queries only the workspaces table — no cross-module SQL here)
        ws_svc = WorkspaceService(self._session)
        tz_str, _ = await ws_svc.get_workspace_timezone_currency(workspace_id)

        # Step 4: dispatch by kind — each branch instantiates the owning
        # service with the same session so RLS policies apply uniformly.
        # Label resolution (T6) happens in the caller after this returns.
        match spec.kind:
            case ReportKind.deal:
                rows, totals = await DealService(self._session).aggregate(
                    spec, ws_tz=tz_str
                )
            case ReportKind.lead:
                rows, totals = await LeadService(self._session).aggregate(
                    spec, ws_tz=tz_str
                )
            case ReportKind.task:
                rows, totals = await TaskService(self._session).aggregate(
                    spec, ws_tz=tz_str
                )
            case ReportKind.activity:
                rows, totals = await ActivityService(self._session).aggregate(
                    spec, ws_tz=tz_str
                )
            case _:  # pragma: no cover — all ReportKind values are handled above
                raise ValueError(f"Unhandled report kind: {spec.kind!r}")

        return rows, totals
