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

import csv
import hashlib
import io
import json
import uuid
from typing import Any

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.schemas import AggRow, AggTotals, ReportKind
from app.modules.activity.service import ActivityService
from app.modules.auth.service import AuthService
from app.modules.deal.service import DealService
from app.modules.lead.service import LeadService
from app.modules.pipeline.service import PipelineService
from app.modules.report.compiler import compile_definition
from app.modules.report.models import Report
from app.modules.report.naming import build_report_name
from app.modules.report.repository import ReportRepository
from app.modules.report.schemas import ReportDefinition, ReportRunOut
from app.modules.task.service import TaskService
from app.modules.workspace.service import WorkspaceService

# ---------------------------------------------------------------------------
# Cache constants — mirror analytics _CACHE_TTL = 300
# ---------------------------------------------------------------------------

_CACHE_TTL = 300  # seconds (5 minutes)


def _report_cache_key(
    workspace_id: uuid.UUID,
    report_id: uuid.UUID | None,
    canonical_defn_json: str,
) -> str:
    """Build the Redis cache key for a report run result.

    Format: ``report:run:{workspace_id}:{report_id}:{sha256(canonical_definition_json)}``

    ``report_id`` is the saved report's UUID when running a persisted report;
    ``"adhoc"`` is used as the segment when running a definition inline (no
    saved report — e.g. the preview/explore endpoint in T7).

    ``canonical_defn_json`` must already be canonicalized (sorted keys) before
    being hashed so that semantically identical definitions always produce the
    same key regardless of dict-insertion order.
    """
    defn_hash = hashlib.sha256(canonical_defn_json.encode()).hexdigest()
    id_segment = str(report_id) if report_id is not None else "adhoc"
    return f"report:run:{workspace_id}:{id_segment}:{defn_hash}"


# ---------------------------------------------------------------------------
# CSV rendering — module-level helper (no I/O; mirrors render_overview_csv)
# ---------------------------------------------------------------------------


def render_report_csv(result: ReportRunOut) -> bytes:
    """Serialise a ``ReportRunOut`` to UTF-8 CSV bytes.

    Column order (stable):
        1. Dimension columns — in the order they appear in each row's
           ``dimension_values`` dict (insertion order preserved by Python 3.7+;
           owning repos populate the dict in spec/definition order).
        2. Measure columns — in the order they appear in each row's
           ``measure_values`` dict (same insertion-order guarantee).

    Rows:
        - First row: header (dimension names + measure names).
        - One row per AggRow in ``result.rows``.
        - Final row: totals (empty strings for dimension cells; totals values
          for measure cells).  Omitted when ``result.rows`` is empty because
          there is nothing to sum.

    No SQL or ORM access is performed here.  The function is intentionally
    module-level (not a method) so it can be imported and tested independently
    of the service class and its async session.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)

    # Derive column names from the first row (stable insertion order).
    # When rows is empty, produce a header-only CSV with no data columns.
    if result.rows:
        dim_keys = list(result.rows[0].dimension_values.keys())
        meas_keys = list(result.rows[0].measure_values.keys())
    else:
        dim_keys = []
        meas_keys = list(result.totals.totals.keys())

    # Header row
    writer.writerow(dim_keys + meas_keys)

    # Data rows — one per AggRow
    for row in result.rows:
        data = []
        for dk in dim_keys:
            data.append(row.dimension_values.get(dk, ""))
        for mk in meas_keys:
            data.append(row.measure_values.get(mk, ""))
        writer.writerow(data)

    # Totals row (only when there is at least one data row to sum)
    if result.rows:
        totals_data = [""] * len(dim_keys) + [
            result.totals.totals.get(mk, "") for mk in meas_keys
        ]
        writer.writerow(totals_data)

    return buf.getvalue().encode("utf-8")


# ---------------------------------------------------------------------------
# Report orchestration service
# ---------------------------------------------------------------------------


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
    # CRUD orchestration
    # ------------------------------------------------------------------

    async def create_report(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        name: str | None,
        definition: ReportDefinition,
        visibility: str = "private",
        owner_name: str = "",
    ) -> Report:
        """Persist a new saved report and return the ORM row.

        ``name`` is optional.  A non-blank value is used verbatim (stripped).
        When ``name`` is ``None`` or blank (whitespace only), a
        human-readable name is auto-generated server-side via
        ``build_report_name`` — this is authoritative, so raw API clients
        (not just a UI preview) get the same generated name.  Generation
        resolves the workspace's display name through ``WorkspaceService``
        (never via a direct cross-module model import) and reads
        ``kind``/``date_from``/``date_to`` off ``definition``.

        ``owner_name`` is the creating user's display name; it is only used
        when the generated name needs to disambiguate a private report
        (``visibility == "private"``) with the owner's name.

        ``visibility`` defaults to ``"private"`` — the caller (API layer)
        is responsible for enforcing that publishing with
        ``visibility="workspace"`` requires the ``manage:reports`` permission.
        """
        resolved_name = name.strip() if name is not None else ""
        if not resolved_name:
            ws_svc = WorkspaceService(self._session)
            workspace = await ws_svc.get_workspace(
                workspace_id, organization_id=organization_id
            )
            resolved_name = build_report_name(
                workspace_name=workspace.name,
                kind=definition.kind,
                date_from=definition.date_from,
                date_to=definition.date_to,
                visibility=visibility,
                owner_name=owner_name,
            )

        return await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            name=resolved_name,
            definition=definition.model_dump(mode="json"),
            visibility=visibility,
        )

    async def get_report(
        self,
        report_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
    ) -> Report:
        """Fetch a non-deleted report by id (workspace-scoped).

        Raises ``AppError(E_NOT_FOUND, 404)`` when the report does not exist,
        belongs to a different workspace, or has been soft-deleted.
        """
        report = await self._repo.get_by_id(report_id, workspace_id=workspace_id)
        if report is None:
            raise AppError("E_NOT_FOUND", "Report not found", status_code=404)
        return report

    async def list_reports(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Report], int]:
        """Return (reports, total) for the workspace.

        The session-level RLS policy transparently filters private reports so
        that each caller only sees reports they own plus workspace-visible
        reports.  No additional visibility filter is needed here.
        """
        return await self._repo.list(workspace_id=workspace_id, limit=limit, offset=offset)

    async def update_report(
        self,
        report_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        **fields: Any,
    ) -> Report:
        """Apply partial updates to a saved report.

        Accepted fields (by the repository layer): ``name``, ``definition``,
        ``visibility``.  Unknown fields are forwarded; the ORM will raise if
        the column does not exist.
        """
        report = await self.get_report(report_id, workspace_id=workspace_id)
        return await self._repo.update(report, **fields)

    async def delete_report(
        self,
        report_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
    ) -> None:
        """Soft-delete a saved report (sets ``deleted_at``; never hard-deletes)."""
        report = await self.get_report(report_id, workspace_id=workspace_id)
        await self._repo.soft_delete(report)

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

    # ------------------------------------------------------------------
    # Label resolution (post-pass after raw aggregation)
    # ------------------------------------------------------------------

    async def _resolve_labels(
        self,
        rows: list[AggRow],
        definition: ReportDefinition,
        workspace_id: uuid.UUID,
    ) -> list[AggRow]:
        """Replace UUID dimension values with human-readable labels.

        Owner dimension (``owner``)
        ---------------------------
        ``owner_user_id`` UUIDs are resolved to ``full_name`` via
        ``AuthService.get_user_full_name()``.  Falls back to the UUID string
        when the user is not found.

        Stage dimension (``stage``)
        ---------------------------
        ``stage_id`` UUIDs are resolved to stage names via
        ``PipelineService.list(workspace_id)``, which returns all pipelines
        with their stages eager-loaded — the same approach analytics uses for
        ``stage_name_map``.  Falls back to the UUID string when the stage id
        is absent from the map.

        Other dimensions (source, priority, status, kind, date_period)
        ---------------------------------------------------------------
        These are already human-readable strings; no resolution is needed.

        Constraint
        ----------
        ZERO SQL against foreign tables.  All resolution goes through owning
        services (AuthService → users table scoped by UserRepository;
        PipelineService → pipeline_stages table scoped by its own repo).
        """
        dim_set = {d.value for d in definition.dimensions}

        # ------------------------------------------------------------------
        # Build stage_name_map if the stage dimension is requested
        # ------------------------------------------------------------------
        stage_name_map: dict[str, str] = {}
        if "stage" in dim_set:
            pipeline_svc = PipelineService(self._session)
            pipelines = await pipeline_svc.list(workspace_id=workspace_id)
            for pipeline in pipelines:
                for stage in pipeline.stages:
                    if stage.deleted_at is None:
                        stage_name_map[str(stage.id)] = stage.name

        # ------------------------------------------------------------------
        # Build owner_name_map if the owner dimension is requested
        # ------------------------------------------------------------------
        owner_name_map: dict[str, str] = {}
        if "owner" in dim_set:
            auth_svc = AuthService(self._session)
            # Collect unique, non-null owner UUID strings from rows
            unique_owner_ids: set[str] = set()
            for row in rows:
                val = row.dimension_values.get("owner")
                if val is not None and val != "":
                    unique_owner_ids.add(str(val))
            # Resolve each unique id (sequential — session not thread-safe)
            for owner_id_str in unique_owner_ids:
                try:
                    uid = uuid.UUID(owner_id_str)
                    name = await auth_svc.get_user_full_name(uid)
                    owner_name_map[owner_id_str] = name if name is not None else owner_id_str
                except (ValueError, TypeError):
                    owner_name_map[owner_id_str] = owner_id_str

        # ------------------------------------------------------------------
        # Short-circuit: no resolution needed
        # ------------------------------------------------------------------
        if not stage_name_map and not owner_name_map:
            return rows

        # ------------------------------------------------------------------
        # Apply label substitution to each row (create new AggRow instances)
        # ------------------------------------------------------------------
        resolved: list[AggRow] = []
        for row in rows:
            new_dim_vals = dict(row.dimension_values)

            if "stage" in new_dim_vals and new_dim_vals["stage"] is not None:
                stage_val = str(new_dim_vals["stage"])
                new_dim_vals["stage"] = stage_name_map.get(stage_val, stage_val)

            if "owner" in new_dim_vals and new_dim_vals["owner"] is not None:
                owner_val = str(new_dim_vals["owner"])
                new_dim_vals["owner"] = owner_name_map.get(owner_val, owner_val)

            resolved.append(
                AggRow(
                    dimension_values=new_dim_vals,
                    measure_values=row.measure_values,
                )
            )

        return resolved

    # ------------------------------------------------------------------
    # Full run: aggregation + label resolution + 5-min Redis cache
    # ------------------------------------------------------------------

    async def run(
        self,
        definition: ReportDefinition,
        workspace_id: uuid.UUID,
        *,
        redis: Redis,
        report_id: uuid.UUID | None = None,
    ) -> ReportRunOut:
        """Execute a report definition and return resolved, cached results.

        Steps
        -----
        1. Canonicalize the definition (sorted-key JSON) and derive the
           SHA-256 hash for the cache key.
        2. Check Redis for a cached result — on hit, deserialise and return
           immediately (no DB calls).
        3. On cache miss: call ``run_aggregation`` to get raw rows/totals,
           then ``_resolve_labels`` to substitute UUIDs with display labels.
        4. Store the resolved ``ReportRunOut`` in Redis with a 300-second TTL.
        5. Return the freshly computed result.

        Cache key
        ---------
        ``report:run:{workspace_id}:{report_id}:{sha256(canonical_definition_json)}``

        When ``report_id`` is ``None`` (ad-hoc preview, no saved report),
        the segment is ``"adhoc"``.

        Parameters
        ----------
        definition:
            The DSL to execute.  For saved reports, the caller loads the
            ``reports.definition`` JSONB and deserialises it here.
        workspace_id:
            RLS-scoped workspace UUID.
        redis:
            Injected Redis client (from FastAPI dependency).
        report_id:
            UUID of the saved report (for saved-report runs) or ``None``
            (for ad-hoc / preview runs).
        """
        # Step 1: canonical JSON → SHA-256 hash
        canon_json = json.dumps(definition.model_dump(mode="json"), sort_keys=True)
        cache_key = _report_cache_key(workspace_id, report_id, canon_json)

        # Step 2: cache hit?
        cached = await redis.get(cache_key)
        if cached is not None:
            return ReportRunOut.model_validate(json.loads(cached))

        # Step 3a: raw aggregation (dispatches to owning module service)
        rows, totals = await self.run_aggregation(definition, workspace_id)

        # Step 3b: label resolution post-pass (owner id→name, stage id→name)
        resolved_rows = await self._resolve_labels(rows, definition, workspace_id)

        result = ReportRunOut(rows=resolved_rows, totals=totals)

        # Step 4: store resolved result in Redis (TTL = 300 s)
        await redis.setex(
            cache_key, _CACHE_TTL, json.dumps(result.model_dump(mode="json"))
        )

        return result
