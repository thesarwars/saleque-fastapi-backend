from __future__ import annotations

import datetime
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.csv_coerce import parse_amount_to_cents
from app.core.csv_enums import DEAL_PRIORITY_SYNONYMS, coerce_enum
from app.core.exceptions import AppError
from app.core.schemas import AggregationSpec, AggRow, AggTotals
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


async def _notify_deal_stage_changed(
    session: AsyncSession,
    *,
    deal: Deal,
    actor_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Create a deal.stage_changed notification for the deal owner.

    Excludes the actor (no self-notification when the owner changes their
    own deal's stage). Returns the list of newly-inserted notification ids
    (may be empty). Uses NotificationService (service surface only — no
    direct ORM/repo imports), mirroring the task.assigned producer in
    app/modules/task/service.py.
    """
    owner = deal.owner_user_id
    if owner is None or owner == actor_id:
        return []

    from app.modules.notification.service import NotificationService  # noqa: PLC0415

    notif_svc = NotificationService(session)
    return await notif_svc.create(
        event_kind="deal.stage_changed",
        payload={
            "deal_id": str(deal.id),
            "name": deal.name,
            "stage_id": str(deal.stage_id),
            "changed_by": str(actor_id),
        },
        recipients=[owner],
        channels=["in_app", "email"],
        dedup_key=f"deal.stage_changed:{deal.id}:{deal.stage_id}",
        workspace_id=workspace_id,
        deep_link=f"/deals/{deal.id}",
    )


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

    # ------------------------------------------------------------------
    # EPIC-18 CSV import/export — generalized (csvio orchestration)
    # Deals NEVER dedupe (insert-only). Pipeline/stage are resolved layered:
    # mapped name column -> wizard default ids -> workspace default pipeline.
    # ------------------------------------------------------------------

    EXPORT_COLUMNS: list[str] = [
        "id", "name", "amount_cents", "currency", "priority", "source",
        "contact_name", "contact_email", "pipeline", "stage", "close_date",
        "created_at", "updated_at",
    ]

    def export_columns(self) -> list[str]:
        return list(self.EXPORT_COLUMNS)

    async def _pipeline_index(self, workspace_id: uuid.UUID):
        """Build {pipeline_id: (name, {stage_id: name})} + name lookups, cached per instance."""
        cache = getattr(self, "_pl_index_cache", None)
        if cache is not None:
            return cache
        from app.modules.pipeline.service import PipelineService

        pipelines = await PipelineService(self._session).list(workspace_id=workspace_id)
        id_names: dict[uuid.UUID, str] = {}
        stage_names: dict[uuid.UUID, str] = {}
        by_pname: dict[str, object] = {}
        default_pipeline = None
        for p in pipelines:
            id_names[p.id] = p.name
            by_pname[p.name.strip().lower()] = p
            if p.is_default and default_pipeline is None:
                default_pipeline = p
            for s in p.stages:
                if s.deleted_at is None:
                    stage_names[s.id] = s.name
        fallback = default_pipeline or (pipelines[0] if pipelines else None)
        cache = (id_names, stage_names, by_pname, fallback)
        self._pl_index_cache = cache
        return cache

    async def iter_export(
        self,
        *,
        workspace_id: uuid.UUID,
        ids: list[uuid.UUID] | None = None,
    ):
        id_names, stage_names, _by_pname, _default = await self._pipeline_index(workspace_id)
        if ids is not None:
            rows = await self._repo.get_by_ids(ids, workspace_id=workspace_id)
            for deal in rows:
                yield deal.id, self._export_row(deal, id_names, stage_names)
            return
        after: uuid.UUID | None = None
        while True:
            batch = await self._repo.list_for_export(workspace_id=workspace_id, after_id=after)
            if not batch:
                break
            for deal in batch:
                yield deal.id, self._export_row(deal, id_names, stage_names)
            after = batch[-1].id

    @staticmethod
    def _export_row(deal: Deal, id_names: dict, stage_names: dict) -> list[str]:
        return [
            str(deal.id),
            deal.name,
            f"{deal.amount_cents / 100:.2f}" if deal.amount_cents is not None else "",
            deal.currency,
            deal.priority,
            deal.source or "",
            deal.contact_name or "",
            deal.contact_email or "",
            id_names.get(deal.pipeline_id, ""),
            stage_names.get(deal.stage_id, ""),
            deal.close_date.isoformat() if deal.close_date else "",
            deal.created_at.isoformat(),
            deal.updated_at.isoformat(),
        ]

    async def import_row(
        self,
        values: dict[str, str],
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        dedupe_on_match: str = "skip",  # ignored — deals never dedupe
        defaults: dict[str, str] | None = None,
        custom_fields: dict[str, str] | None = None,
        tags: list[str] | None = None,
        default_region: str | None = None,  # noqa: ARG002 — deals carry no phone
    ) -> tuple[str, uuid.UUID | None, str | None]:
        """Insert one deal row (never dedupes). Resolves pipeline/stage layered.

        custom_fields: {cf_id_str: raw_value} — best-effort; a CF error appends
        to the error message but the row stays created.
        tags: list of tag names to apply — best-effort (auto-create if absent).
        """
        defaults = defaults or {}
        name = (values.get("name") or "").strip()
        if not name:
            return ("error", None, "name is required")

        _id_names, _stage_names, by_pname, default_pipeline = (
            await self._pipeline_index(workspace_id)
        )

        # Resolve pipeline: mapped name -> default id -> workspace default.
        pipeline_obj = None
        pname = (values.get("pipeline") or "").strip().lower()
        if pname and pname in by_pname:
            pipeline_obj = by_pname[pname]
        elif defaults.get("pipeline_id"):
            try:
                pid = uuid.UUID(defaults["pipeline_id"])
                pipeline_obj = next((p for p in by_pname.values() if p.id == pid), None)
            except ValueError:
                pipeline_obj = None
        if pipeline_obj is None:
            pipeline_obj = default_pipeline
        if pipeline_obj is None:
            return ("error", None, "no pipeline available to assign the deal")

        live_stages = [s for s in pipeline_obj.stages if s.deleted_at is None]
        # Resolve stage: mapped name -> default id -> default/first stage of pipeline.
        stage_obj = None
        sname = (values.get("stage") or "").strip().lower()
        if sname:
            stage_obj = next((s for s in live_stages if s.name.strip().lower() == sname), None)
        if stage_obj is None and defaults.get("stage_id"):
            try:
                sid = uuid.UUID(defaults["stage_id"])
                stage_obj = next((s for s in live_stages if s.id == sid), None)
            except ValueError:
                stage_obj = None
        if stage_obj is None:
            stage_obj = next((s for s in live_stages if s.is_default), None) or (
                min(live_stages, key=lambda s: s.position) if live_stages else None
            )
        if stage_obj is None:
            return ("error", None, "no stage available in the resolved pipeline")

        priority, _known = coerce_enum(
            values.get("priority"),
            valid=VALID_PRIORITIES,
            default="Medium",
            synonyms=DEAL_PRIORITY_SYNONYMS,
        )

        extra_errors: list[str] = []

        try:
            payload = DealCreateIn(
                pipeline_id=pipeline_obj.id,
                stage_id=stage_obj.id,
                name=name,
                amount_cents=parse_amount_to_cents(values.get("amount_cents")) or 0,
                currency=values.get("currency") or "USD",
                priority=priority,
                source=values.get("source") or None,
                contact_name=values.get("contact_name") or None,
                contact_email=values.get("contact_email") or None,
            )
            created = await self.create(
                payload,
                organization_id=organization_id,
                workspace_id=workspace_id,
                owner_user_id=owner_user_id,
            )
            record_id = created.id
            row_status = "created"

            # Best-effort: apply custom field values.
            if custom_fields:
                from app.modules.custom_field.service import CustomFieldService

                cf_svc = CustomFieldService(self._session)
                for cf_id_str, raw_val in custom_fields.items():
                    try:
                        await cf_svc.set_value(
                            workspace_id=workspace_id,
                            field_id=uuid.UUID(cf_id_str),
                            record_kind="deal",
                            record_id=record_id,
                            value=raw_val,
                        )
                    except Exception as cf_exc:  # noqa: BLE001
                        extra_errors.append(f"cf:{cf_id_str}: {cf_exc}")

            # Best-effort: apply tags.
            if tags:
                from app.modules.tag.service import TagService

                tag_svc = TagService(self._session)
                for tag_name in tags:
                    try:
                        await tag_svc.tag_record(
                            workspace_id=workspace_id,
                            record_kind="deal",
                            record_id=record_id,
                            name=tag_name,
                            allow_create=True,
                        )
                    except Exception as tag_exc:  # noqa: BLE001
                        extra_errors.append(f"tag:{tag_name}: {tag_exc}")

            err_msg = "; ".join(extra_errors) if extra_errors else None
            if extra_errors:
                row_status = "error"
            return (row_status, record_id, err_msg)
        except Exception as exc:  # noqa: BLE001
            return ("error", None, str(exc))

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
        won_stage_ids: frozenset[uuid.UUID] | None = None,
        won_from: datetime.datetime | None = None,
        won_to: datetime.datetime | None = None,
        q: str | None = None,
        cursor: str | None = None,
        offset: int | None = None,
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
            won_stage_ids=won_stage_ids,
            won_from=won_from,
            won_to=won_to,
            q=q,
            cursor=cursor,
            offset=offset,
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
            won_stage_ids=won_stage_ids,
            won_from=won_from,
            won_to=won_to,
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
    ) -> tuple[Deal, list[uuid.UUID]]:
        """Update a deal and, on a stage change, notify the deal owner.

        Returns (deal, new_notification_ids). new_notification_ids may be
        empty. Callers MUST enqueue fanout POST-COMMIT by calling
        NotificationService.enqueue_fanout(new_notification_ids).
        """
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
            return deal, []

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

        # Produce a stage-change notification for the same criterion the
        # deal endpoint already uses to audit/dispatch DEAL_STAGE_CHANGED —
        # "stage_id" present in the patch (see app/modules/deal/api/internal.py).
        new_notif_ids: list[uuid.UUID] = []
        if "stage_id" in updates and caller_user_id is not None:
            new_notif_ids = await _notify_deal_stage_changed(
                self._session,
                deal=deal,
                actor_id=caller_user_id,
                workspace_id=workspace_id,
            )

        return deal, new_notif_ids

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

    async def purge(
        self,
        deal_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Mark a trashed deal as purged (sets purged_at). Does NOT delete from DB."""
        deal = await self._repo.get_soft_deleted(deal_id, workspace_id=workspace_id)
        if deal is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted deal not found", status_code=404)
        await self._repo.purge_row(deal)
        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="deal.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="deal",
            resource_id=str(deal_id),
        )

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
        *,
        workspace_id: uuid.UUID,
    ) -> int:
        """SUM(amount_cents) of WON deals closed in [period_start, period_end).

        ``win_stage_ids`` must be the set of pipeline_stage ids where win=True
        for the workspace, obtained from PipelineService.win_stage_ids().
        ``workspace_id`` scopes the query explicitly — analytics must not rely on
        RLS alone, which a superuser DB connection would bypass.

        Returns 0 when win_stage_ids is empty or no deals match.
        No FX normalization (MVP rule — amounts are summed as-is).
        """
        return await self._repo.revenue_summary(
            period_start, period_end, win_stage_ids, workspace_id=workspace_id
        )

    async def won_count(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        win_stage_ids: frozenset[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> int:
        """COUNT of WON deals closed in [period_start, period_end).

        ``win_stage_ids`` must be the set of pipeline_stage ids where win=True
        for the workspace.  ``workspace_id`` scopes the query explicitly (see
        revenue_summary). Returns 0 when win_stage_ids is empty.
        """
        return await self._repo.won_count(
            period_start, period_end, win_stage_ids, workspace_id=workspace_id
        )

    async def deals_by_stage(
        self,
        *,
        workspace_id: uuid.UUID,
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
        return await self._repo.deals_by_stage_counts(workspace_id=workspace_id)

    async def converted_lead_count(
        self,
        lead_ids: frozenset[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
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
        return await self._repo.converted_lead_count(lead_ids, workspace_id=workspace_id)

    async def revenue_series(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        win_stage_ids: frozenset[uuid.UUID],
        *,
        granularity: str,
        tz_name: str,
        workspace_id: uuid.UUID,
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
            workspace_id=workspace_id,
        )

    # ------------------------------------------------------------------
    # EPIC-21 / STORY-074 T4 — Report builder aggregation
    # ------------------------------------------------------------------

    async def aggregate(
        self,
        spec: AggregationSpec,
        *,
        ws_tz: str = "UTC",
    ) -> tuple[list[AggRow], AggTotals]:
        """Delegate to DealRepository.aggregate().

        ``ws_tz`` is an IANA timezone string the caller resolves from
        WorkspaceService.get_workspace_timezone_currency() before calling here.
        """
        return await self._repo.aggregate(spec, ws_tz=ws_tz)
