from __future__ import annotations

import datetime
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.deal.models import Deal
from app.modules.deal.repository import DealRepository, RevenuePoint, StageCount
from app.modules.deal.schemas import (
    VALID_PRIORITIES,
    BoardOut,
    BoardStageOut,
    DealCreateIn,
    DealListOut,
    DealOut,
    DealUpdateIn,
    LoseIn,
    WinIn,
)
from app.modules.tag.repository import TagRepository
from app.modules.tag.schemas import TagOut


class DealService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = DealRepository(session)
        self._tag_repo = TagRepository(session)
        self._session = session

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _pipeline_repo(self):
        from app.modules.pipeline.repository import PipelineRepository

        return PipelineRepository(self._session)

    async def _validate_stage_in_pipeline(
        self,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> None:
        """Validate that stage_id belongs to pipeline_id; raises 422 if not."""
        repo = self._pipeline_repo()
        pipeline = await repo.get(pipeline_id, workspace_id=workspace_id)
        if pipeline is None:
            raise AppError("E_NOT_FOUND", "Pipeline not found", status_code=422)
        stage = await repo.get_stage(stage_id, pipeline_id=pipeline_id)
        if stage is None:
            raise AppError(
                "E_INVALID_STAGE",
                "stage_id does not belong to the specified pipeline_id",
                status_code=422,
            )

    async def _enrich_deal(self, deal: Deal, workspace_id: uuid.UUID) -> None:
        """Attach tags to deal.__dict__ for serialization."""
        tags = await self._tag_repo.get_for_record(
            workspace_id=workspace_id, record_kind="deal", record_id=deal.id
        )
        deal.__dict__["tags"] = [TagOut.model_validate(t) for t in tags]
        deal.__dict__["ai_insights"] = []

    async def _get_or_404(self, deal_id: uuid.UUID, workspace_id: uuid.UUID) -> Deal:
        deal = await self._repo.get(deal_id, workspace_id=workspace_id)
        if deal is None:
            raise AppError("E_NOT_FOUND", "Deal not found", status_code=404)
        return deal

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    async def create(
        self,
        payload: DealCreateIn,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
    ) -> Deal:
        if payload.priority not in VALID_PRIORITIES:
            raise AppError(
                "E_INVALID_PRIORITY",
                "Invalid priority; must be High, Medium, or Low",
                status_code=422,
            )

        # Validate stage belongs to pipeline
        await self._validate_stage_in_pipeline(payload.pipeline_id, payload.stage_id, workspace_id)

        # Determine owner
        effective_owner = payload.owner_user_id or owner_user_id

        data = payload.model_dump(exclude_none=True, exclude={"owner_user_id", "custom_fields"})
        deal = await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=effective_owner,
            **data,
        )
        await self._enrich_deal(deal, workspace_id)
        return deal

    async def get(self, deal_id: uuid.UUID, *, workspace_id: uuid.UUID) -> Deal:
        deal = await self._get_or_404(deal_id, workspace_id)
        await self._enrich_deal(deal, workspace_id)
        return deal

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        stage_id: uuid.UUID | None = None,
        pipeline_id: uuid.UUID | None = None,
        account_id: uuid.UUID | None = None,
        owner_user_id: uuid.UUID | None = None,
        priority: str | None = None,
        source: str | None = None,
        tag_id: uuid.UUID | None = None,
        close_date_from: datetime.date | None = None,
        close_date_to: datetime.date | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> DealListOut:
        rows, next_cursor = await self._repo.list(
            workspace_id=workspace_id,
            stage_id=stage_id,
            pipeline_id=pipeline_id,
            account_id=account_id,
            owner_user_id=owner_user_id,
            priority=priority,
            source=source,
            tag_id=tag_id,
            close_date_from=close_date_from,
            close_date_to=close_date_to,
            q=q,
            cursor=cursor,
            limit=limit,
        )
        total = await self._repo.count(
            workspace_id=workspace_id,
            stage_id=stage_id,
            pipeline_id=pipeline_id,
            account_id=account_id,
            owner_user_id=owner_user_id,
            priority=priority,
            source=source,
            tag_id=tag_id,
            close_date_from=close_date_from,
            close_date_to=close_date_to,
            q=q,
        )
        items = []
        for r in rows:
            await self._enrich_deal(r, workspace_id)
            items.append(DealOut.model_validate(r))
        return DealListOut(items=items, next_cursor=next_cursor, total=total)

    async def update(
        self,
        deal_id: uuid.UUID,
        payload: DealUpdateIn,
        *,
        workspace_id: uuid.UUID,
        if_match: datetime.datetime | None = None,
        is_manager: bool = False,
        caller_user_id: uuid.UUID | None = None,
    ) -> Deal:
        deal = await self._get_or_404(deal_id, workspace_id)

        # HIGH-2: members may only mutate their own deals
        if not is_manager and caller_user_id is not None and deal.owner_user_id != caller_user_id:
            raise AppError(
                "E_PERM_DENIED",
                "You can only modify your own deals. "
                "A manager or admin is required to modify deals owned by others.",
                status_code=403,
            )

        # Check terminal-stage restriction for non-managers
        await self._check_not_terminal_for_non_manager(deal, workspace_id, is_manager)

        # Validate stage if being changed
        updates = payload.model_dump(exclude_unset=True)
        if "stage_id" in updates or "pipeline_id" in updates:
            new_pipeline_id = updates.get("pipeline_id", deal.pipeline_id)
            new_stage_id = updates.get("stage_id", deal.stage_id)
            await self._validate_stage_in_pipeline(new_pipeline_id, new_stage_id, workspace_id)

        if not updates:
            await self._enrich_deal(deal, workspace_id)
            return deal

        if if_match is not None:
            result = await self._repo.update_with_if_match(deal, if_match, **updates)
            if result is None:
                raise AppError(
                    "E_CONFLICT",
                    "Deal was modified by another request. Fetch the latest version and retry.",
                    status_code=409,
                    extra={"current_updated_at": deal.updated_at.isoformat()},
                )
            deal = result
        else:
            deal = await self._repo.update(deal, **updates)

        await self._enrich_deal(deal, workspace_id)
        return deal

    async def delete(
        self,
        deal_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        is_manager: bool = False,
        caller_user_id: uuid.UUID | None = None,
    ) -> None:
        deal = await self._get_or_404(deal_id, workspace_id)

        # HIGH-2: members may only delete their own deals
        if not is_manager and caller_user_id is not None and deal.owner_user_id != caller_user_id:
            raise AppError(
                "E_PERM_DENIED",
                "You can only delete your own deals. "
                "A manager or admin is required to delete deals owned by others.",
                status_code=403,
            )

        await self._repo.soft_delete(deal)

    # ------------------------------------------------------------------
    # Win / Lose
    # ------------------------------------------------------------------

    async def _check_not_terminal_for_non_manager(
        self,
        deal: Deal,
        workspace_id: uuid.UUID,
        is_manager: bool,
    ) -> None:
        """If deal is in a terminal stage, only managers can mutate it."""
        if is_manager:
            return
        repo = self._pipeline_repo()
        stage = await repo.get_stage(deal.stage_id, pipeline_id=deal.pipeline_id)
        if stage is not None and stage.is_terminal:
            raise AppError(
                "E_DEAL_TERMINAL",
                "This deal is in a terminal stage and is read-only. "
                "A manager or admin is required to modify it.",
                status_code=403,
            )

    async def _check_not_already_terminal(
        self,
        deal: Deal,
        workspace_id: uuid.UUID,
    ) -> None:
        """Raise 409 if the deal is already in a terminal stage (win or lose idempotency guard)."""
        repo = self._pipeline_repo()
        stage = await repo.get_stage(deal.stage_id, pipeline_id=deal.pipeline_id)
        if stage is not None and stage.is_terminal:
            raise AppError(
                "E_DEAL_ALREADY_TERMINAL",
                "This deal is already in a terminal stage (won or lost) "
                "and cannot be won/lost again.",
                status_code=409,
            )

    async def _get_terminal_stage(
        self,
        pipeline_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        win: bool,
    ):
        """Find the terminal stage for win=True/False; picks deterministically (lowest position)."""
        from sqlalchemy import select as sa_select

        from app.modules.pipeline.models import PipelineStage

        result = await self._session.execute(
            sa_select(PipelineStage)
            .where(
                PipelineStage.pipeline_id == pipeline_id,
                PipelineStage.is_terminal.is_(True),
                PipelineStage.win.is_(win),
                PipelineStage.deleted_at.is_(None),
            )
            .order_by(PipelineStage.position.asc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def win(
        self,
        deal_id: uuid.UUID,
        payload: WinIn,
        *,
        workspace_id: uuid.UUID,
        if_match: datetime.datetime | None = None,
        is_manager: bool = False,
        caller_user_id: uuid.UUID | None = None,
    ) -> Deal:
        deal = await self._get_or_404(deal_id, workspace_id)

        # HIGH-2: members may only win their own deals
        if not is_manager and caller_user_id is not None and deal.owner_user_id != caller_user_id:
            raise AppError(
                "E_PERM_DENIED",
                "You can only modify your own deals. "
                "A manager or admin is required to modify deals owned by others.",
                status_code=403,
            )

        # HIGH-1a: reject if deal is already in a terminal stage
        await self._check_not_terminal_for_non_manager(deal, workspace_id, is_manager)

        # HIGH-1b: idempotency guard — reject if already won/lost
        await self._check_not_already_terminal(deal, workspace_id)

        terminal_stage = await self._get_terminal_stage(deal.pipeline_id, workspace_id, win=True)
        if terminal_stage is None:
            raise AppError(
                "E_NO_TERMINAL_STAGE",
                "No 'Closed Won' terminal stage found for this pipeline. "
                "Please configure one at /settings/pipelines.",
                status_code=422,
            )

        now = datetime.datetime.now(datetime.UTC)
        updates: dict = {
            "stage_id": terminal_stage.id,
            "closed_at": now,
        }
        if payload.close_reason is not None:
            updates["close_reason"] = payload.close_reason

        if if_match is not None:
            result = await self._repo.update_with_if_match(deal, if_match, **updates)
            if result is None:
                raise AppError(
                    "E_CONFLICT",
                    "Deal was modified by another request. Fetch the latest version and retry.",
                    status_code=409,
                    extra={"current_updated_at": deal.updated_at.isoformat()},
                )
            deal = result
        else:
            deal = await self._repo.update(deal, **updates)

        await self._enrich_deal(deal, workspace_id)
        return deal

    async def lose(
        self,
        deal_id: uuid.UUID,
        payload: LoseIn,
        *,
        workspace_id: uuid.UUID,
        if_match: datetime.datetime | None = None,
        is_manager: bool = False,
        caller_user_id: uuid.UUID | None = None,
    ) -> Deal:
        deal = await self._get_or_404(deal_id, workspace_id)

        # HIGH-2: members may only lose their own deals
        if not is_manager and caller_user_id is not None and deal.owner_user_id != caller_user_id:
            raise AppError(
                "E_PERM_DENIED",
                "You can only modify your own deals. "
                "A manager or admin is required to modify deals owned by others.",
                status_code=403,
            )

        # HIGH-1a: reject if deal is already in a terminal stage
        await self._check_not_terminal_for_non_manager(deal, workspace_id, is_manager)

        # HIGH-1b: idempotency guard — reject if already won/lost
        await self._check_not_already_terminal(deal, workspace_id)

        terminal_stage = await self._get_terminal_stage(deal.pipeline_id, workspace_id, win=False)
        if terminal_stage is None:
            raise AppError(
                "E_NO_TERMINAL_STAGE",
                "No 'Closed Lost' terminal stage found for this pipeline. "
                "Please configure one at /settings/pipelines.",
                status_code=422,
            )

        now = datetime.datetime.now(datetime.UTC)
        updates: dict = {
            "stage_id": terminal_stage.id,
            "closed_at": now,
            "close_reason": payload.close_reason,
        }

        if if_match is not None:
            result = await self._repo.update_with_if_match(deal, if_match, **updates)
            if result is None:
                raise AppError(
                    "E_CONFLICT",
                    "Deal was modified by another request. Fetch the latest version and retry.",
                    status_code=409,
                    extra={"current_updated_at": deal.updated_at.isoformat()},
                )
            deal = result
        else:
            deal = await self._repo.update(deal, **updates)

        await self._enrich_deal(deal, workspace_id)
        return deal

    # ------------------------------------------------------------------
    # Board
    # ------------------------------------------------------------------

    async def board(
        self,
        *,
        workspace_id: uuid.UUID,
        pipeline_id: uuid.UUID | None = None,
    ) -> BoardOut:
        repo = self._pipeline_repo()

        if pipeline_id is not None:
            pipeline = await repo.get(pipeline_id, workspace_id=workspace_id)
            if pipeline is None:
                raise AppError("E_NOT_FOUND", "Pipeline not found", status_code=404)
        else:
            # Default to workspace default deal pipeline
            pipelines = await repo.list(workspace_id=workspace_id, kind="deal")
            default_pipeline = next(
                (p for p in pipelines if p.is_default), pipelines[0] if pipelines else None
            )
            if default_pipeline is None:
                raise AppError(
                    "E_NOT_FOUND",
                    "No deal pipeline found for this workspace. "
                    "Please configure one at /settings/pipelines.",
                    status_code=404,
                )
            pipeline = default_pipeline

        # stages are already loaded via selectinload in PipelineRepository.get
        stages = sorted(
            [s for s in pipeline.stages if s.deleted_at is None],
            key=lambda s: s.position,
        )

        board_stages: list[BoardStageOut] = []
        for stage in stages:
            deals, stage_next_cursor = await self._repo.board_deals_for_pipeline(
                workspace_id=workspace_id,
                pipeline_id=pipeline.id,
                stage_id=stage.id,
                limit=50,
            )
            deal_outs: list[DealOut] = []
            for d in deals:
                await self._enrich_deal(d, workspace_id)
                deal_outs.append(DealOut.model_validate(d))
            board_stages.append(
                BoardStageOut(
                    id=stage.id,
                    name=stage.name,
                    color=stage.color,
                    deals=deal_outs,
                    next_cursor=stage_next_cursor,
                )
            )
        return BoardOut(stages=board_stages)

    # ------------------------------------------------------------------
    # Trash lifecycle (EPIC-16 / STORY-061)
    # ------------------------------------------------------------------

    async def list_trash(
        self,
        workspace_id: uuid.UUID,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Deal], int]:
        """Return (items, total) of soft-deleted deals for this workspace.

        Each row has enough fields to build a TrashItem:
        kind="deal", id, label=name, deleted_at, workspace_id.
        """
        return await self._repo.list_soft_deleted(
            workspace_id=workspace_id, limit=limit, offset=offset
        )

    async def restore(
        self,
        deal_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> Deal:
        """Restore (un-delete) a soft-deleted deal.

        Restores ONLY the deal row (deleted_at cleared). Children that were
        independently soft-deleted before the deal was deleted are intentionally
        left in the trash — they were deleted by user action and must not be
        silently resurrected by a parent restore.
        Records an audit row in the same transaction.
        """
        deal = await self._repo.get_soft_deleted(deal_id, workspace_id=workspace_id)
        if deal is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted deal not found", status_code=404)

        deal = await self._repo.restore_row(deal)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="deal.restored",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="deal",
            resource_id=str(deal_id),
        )
        return deal

    async def hard_delete(
        self,
        deal_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Permanently delete a soft-deleted deal and cascade-delete its tasks + activities.

        Order: delete children first (FK-safe), then the deal.
        - Direct activities on the deal are deleted first via ActivityService.
        - Tasks (and their child activities) are deleted next via TaskService.
        - Then the deal row itself is permanently deleted.
        attachment_links rows for these activities become orphans handled by
        the existing orphan-purge worker — no cross-module SQL is issued here.
        Records an audit row in the same transaction.
        """
        deal = await self._repo.get_soft_deleted(deal_id, workspace_id=workspace_id)
        if deal is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted deal not found", status_code=404)

        # Cascade: hard-delete activities directly on the deal
        from app.modules.activity.service import ActivityService
        activity_svc = ActivityService(self._session)
        await activity_svc.hard_delete_cascade_for_parent(
            workspace_id=workspace_id,
            parent_kind="deal",
            parent_id=deal_id,
        )

        # Cascade: hard-delete tasks (and their child activities) for this deal
        from app.modules.task.service import TaskService
        task_svc = TaskService(self._session)
        await task_svc.hard_delete_cascade_for_parent(
            workspace_id=workspace_id,
            parent_kind="deal",
            parent_id=deal_id,
        )

        await self._repo.hard_delete_row(deal)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="deal.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="deal",
            resource_id=str(deal_id),
        )

    # ------------------------------------------------------------------
    # Account rollup (called by account module — EPIC-05 integration)
    # ------------------------------------------------------------------

    async def rollup_by_account_ids(
        self,
        account_ids: list[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> dict[uuid.UUID, tuple[int, int]]:
        """Return {account_id: (open_deals_count, sum_amount_cents)}."""
        return await self._repo.rollup_by_account_ids(account_ids, workspace_id=workspace_id)

    # ------------------------------------------------------------------
    # Analytics aggregates (EPIC-14 / STORY-054)
    #
    # Each method accepts explicit period bounds [period_start, period_end)
    # so the analytics orchestrator can call them twice (current vs prior
    # period) without requiring separate "prior_*" method variants.
    #
    # Cross-module dependencies (win_stage_ids, lead cohort) are resolved
    # by the caller and passed in as frozen id sets — no cross-module
    # joins happen here.
    # ------------------------------------------------------------------

    async def count_deals_not_in_stage_ids(
        self,
        exclude_stage_ids: frozenset[uuid.UUID],
    ) -> int:
        """Return the count of non-deleted workspace deals NOT in the excluded stages.

        Used by GetStartedService (EPIC-16, STORY-060) to check whether any deal
        has advanced past the first stage of the default pipeline.  The caller
        resolves the first-stage id set via PipelineService and passes it here.
        Session-level RLS is applied upstream.
        """
        return await self._repo.count_deals_not_in_stage_ids(exclude_stage_ids)

    async def revenue_summary(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        win_stage_ids: frozenset[uuid.UUID],
    ) -> int:
        """SUM(amount_cents) of WON deals closed in [period_start, period_end).

        ``win_stage_ids`` must be the set of pipeline_stage ids where win=True
        for the workspace, obtained from PipelineService.win_stage_ids().

        Returns 0 when win_stage_ids is empty or no deals match.
        No FX normalization (MVP rule — amounts are summed as-is).
        """
        return await self._repo.revenue_summary(period_start, period_end, win_stage_ids)

    async def won_count(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        win_stage_ids: frozenset[uuid.UUID],
    ) -> int:
        """COUNT of WON deals closed in [period_start, period_end).

        ``win_stage_ids`` must be the set of pipeline_stage ids where win=True
        for the workspace.  Returns 0 when win_stage_ids is empty.
        """
        return await self._repo.won_count(period_start, period_end, win_stage_ids)

    async def deals_by_stage(
        self,
    ) -> list[StageCount]:
        """Current pipeline snapshot: GROUP BY stage_id for ALL non-deleted deals.

        This is a point-in-time count of deals in each stage — open deals
        (closed_at IS NULL) are INCLUDED.  There is NO period filter.

        This is intentionally different from the closed_at-anchored Revenue and
        Deals-Closed KPIs: the bar chart shows the live pipeline distribution,
        not just deals that closed in a time window.

        See STORY-054: dealsByStage = current snapshot (all non-deleted deals
        grouped by stage_id), distinct from the closed_at-anchored KPIs.

        Returns a list of StageCount(stage_id, count); empty list when no deals exist.
        """
        return await self._repo.deals_by_stage_counts()

    async def converted_lead_count(
        self,
        lead_ids: frozenset[uuid.UUID],
    ) -> int:
        """COUNT(DISTINCT linked_lead_id) where linked_lead_id IN lead_ids.

        Design choice: Option (b).
        The cohort of leads whose created_at falls in the target period is
        computed by LeadService (T4) and passed in as ``lead_ids``.  This
        service then counts how many of those leads have at least one
        associated deal (DISTINCT ensures two deals sharing the same
        linked_lead_id count as a single conversion).

        Returns 0 when lead_ids is empty.
        """
        return await self._repo.converted_lead_count(lead_ids)

    async def revenue_series(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        win_stage_ids: frozenset[uuid.UUID],
        *,
        granularity: str,
        tz_name: str,
    ) -> list[RevenuePoint]:
        """Revenue time-series: SUM(amount_cents) of WON deals per time bucket.

        Delegates to the repository which issues a single date_trunc aggregate
        on the deals table.  Zero-filled buckets are generated for the full
        range so the chart has a continuous series.

        Parameters
        ----------
        period_start, period_end:
            Half-open UTC interval [start, end) — same convention as
            revenue_summary / won_count.
        win_stage_ids:
            Set of pipeline_stage ids where win=True for the workspace.
        granularity:
            ``"daily"`` for ranges ≤ 90 days; ``"monthly"`` for longer ranges.
        tz_name:
            IANA timezone name of the workspace (e.g. "America/New_York").
            Used to anchor daily/monthly bucket boundaries so DST is handled.
        """
        return await self._repo.revenue_series(
            period_start,
            period_end,
            win_stage_ids,
            granularity=granularity,
            tz_name=tz_name,
        )
