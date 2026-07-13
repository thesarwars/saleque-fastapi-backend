from __future__ import annotations

import datetime
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.schemas import AggregationSpec, AggRow, AggTotals
from app.modules.tag.repository import TagRepository
from app.modules.tag.schemas import TagOut
from app.modules.task import recurrence
from app.modules.task.models import Task
from app.modules.task.repository import TaskRepository, TaskTimeEntryRepository
from app.modules.task.schemas import (
    VALID_PARENT_KINDS,
    VALID_PRIORITIES,
    AutoStoppedOut,
    BoardOut,
    BoardStageOut,
    TaskCreateIn,
    TaskListOut,
    TaskOut,
    TaskUpdateIn,
    TimerStartOut,
    TimerStopOut,
)


async def _notify_task_assigned(
    session: AsyncSession,
    *,
    task: Task,
    actor_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Create an assignment notification if assignee != actor and assignee is not None.

    Returns the list of newly-inserted notification ids (may be empty).
    Uses NotificationService (service surface only — no direct ORM/repo imports).
    """
    assignee = task.assignee_user_id
    if assignee is None or assignee == actor_id:
        return []

    from app.modules.notification.service import NotificationService  # noqa: PLC0415

    notif_svc = NotificationService(session)
    return await notif_svc.create(
        event_kind="task.assigned",
        payload={
            "task_id": str(task.id),
            "title": task.name,
            "assigned_by": str(actor_id),
        },
        recipients=[assignee],
        channels=["in_app", "email"],
        dedup_key=f"task.assigned:{task.id}:{assignee}",
        workspace_id=workspace_id,
        deep_link=f"/tasks/{task.id}",
    )


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class TaskService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = TaskRepository(session)
        self._te_repo = TaskTimeEntryRepository(session)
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

    @staticmethod
    def _validate_priority(priority: str) -> None:
        if priority not in VALID_PRIORITIES:
            raise AppError(
                "E_INVALID_PRIORITY",
                "Invalid priority; must be High, Medium, or Low",
                status_code=422,
            )

    @staticmethod
    def _validate_parent_kind(parent_kind: str | None) -> None:
        if parent_kind is not None and parent_kind not in VALID_PARENT_KINDS:
            raise AppError(
                "E_INVALID_PARENT_KIND",
                "Invalid parent_kind; must be lead, account, or deal",
                status_code=422,
            )

    @staticmethod
    def _validate_recurring_rule(rrule_str: str | None) -> None:
        """EPIC-19 / STORY-073 — reject a malformed/unsupported RRULE with a 422.

        A ``None``/empty ``rrule_str`` (no recurrence, or clearing an existing
        one on update) is a no-op — only a non-empty value is validated.
        """
        if not rrule_str:
            return
        try:
            recurrence.validate_rrule(rrule_str)
        except recurrence.InvalidRRuleError as exc:
            raise AppError(
                "E_INVALID_RRULE",
                f"Invalid recurring_rule: {exc}",
                status_code=422,
            ) from exc

    async def _validate_parent_exists(
        self,
        parent_kind: str | None,
        parent_id: uuid.UUID | None,
        workspace_id: uuid.UUID,
    ) -> None:
        """Light existence + workspace check for the polymorphic parent.

        Only runs when BOTH parent_kind and parent_id are provided. Uses each
        module's own repository .get() method — no cross-module joins needed.
        """
        if parent_kind is None or parent_id is None:
            return

        record = None
        if parent_kind == "lead":
            from app.modules.lead.repository import LeadRepository
            record = await LeadRepository(self._session).get(parent_id, workspace_id=workspace_id)
        elif parent_kind == "account":
            from app.modules.account.repository import AccountRepository
            record = await AccountRepository(self._session).get(parent_id, workspace_id=workspace_id)
        elif parent_kind == "deal":
            from app.modules.deal.repository import DealRepository
            record = await DealRepository(self._session).get(parent_id, workspace_id=workspace_id)

        if record is None:
            raise AppError(
                "E_INVALID_PARENT",
                f"No {parent_kind} with id={parent_id} exists in this workspace.",
                status_code=422,
            )

    async def _enrich_task(self, task: Task, workspace_id: uuid.UUID) -> None:
        tags = await self._tag_repo.get_for_record(
            workspace_id=workspace_id, record_kind="task", record_id=task.id
        )
        task.__dict__["tags"] = [TagOut.model_validate(t) for t in tags]

    async def _get_or_404(self, task_id: uuid.UUID, workspace_id: uuid.UUID) -> Task:
        task = await self._repo.get(task_id, workspace_id=workspace_id)
        if task is None:
            raise AppError("E_NOT_FOUND", "Task not found", status_code=404)
        return task

    @staticmethod
    def _check_owner_or_assignee(
        task: Task, is_manager: bool, caller_user_id: uuid.UUID | None
    ) -> None:
        """Non-managers may only mutate tasks they own or are assigned to."""
        if is_manager or caller_user_id is None:
            return
        if caller_user_id not in (task.owner_user_id, task.assignee_user_id):
            raise AppError(
                "E_PERM_DENIED",
                "You can only modify tasks you own or are assigned to. "
                "A manager or admin is required to modify others' tasks.",
                status_code=403,
            )

    async def _check_not_terminal_for_non_manager(
        self, task: Task, is_manager: bool
    ) -> None:
        if is_manager:
            return
        repo = self._pipeline_repo()
        stage = await repo.get_stage(task.stage_id, pipeline_id=task.pipeline_id)
        if stage is not None and stage.is_terminal:
            raise AppError(
                "E_TASK_TERMINAL",
                "This task is in a terminal stage and is read-only. "
                "A manager or admin is required to modify it.",
                status_code=403,
            )

    async def _get_done_stage(self, pipeline_id: uuid.UUID):
        """First terminal ("Done") stage for the task pipeline (lowest position)."""
        from sqlalchemy import select as sa_select

        from app.modules.pipeline.models import PipelineStage

        result = await self._session.execute(
            sa_select(PipelineStage)
            .where(
                PipelineStage.pipeline_id == pipeline_id,
                PipelineStage.is_terminal.is_(True),
                PipelineStage.deleted_at.is_(None),
            )
            .order_by(PipelineStage.position.asc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    async def create(
        self,
        payload: TaskCreateIn,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
    ) -> tuple[Task, list[uuid.UUID]]:
        """Create a task and, if an assignee != creator is set, produce assignment notification.

        Returns (task, new_notification_ids). new_notification_ids may be empty.
        Callers MUST enqueue fanout POST-COMMIT by calling
        NotificationService.enqueue_fanout(new_notification_ids).
        """
        self._validate_priority(payload.priority)
        self._validate_parent_kind(payload.parent_kind)
        self._validate_recurring_rule(payload.recurring_rule)
        await self._validate_parent_exists(payload.parent_kind, payload.parent_id, workspace_id)
        await self._validate_stage_in_pipeline(
            payload.pipeline_id, payload.stage_id, workspace_id
        )

        effective_owner = payload.owner_user_id or owner_user_id
        data = payload.model_dump(
            exclude_none=True, exclude={"owner_user_id", "custom_fields"}
        )
        task = await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=effective_owner,
            **data,
        )
        await self._enrich_task(task, workspace_id)

        new_notif_ids = await _notify_task_assigned(
            self._session,
            task=task,
            actor_id=owner_user_id,
            workspace_id=workspace_id,
        )
        return task, new_notif_ids

    async def get(
        self,
        task_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID | None = None,
    ) -> Task:
        task = await self._get_or_404(task_id, workspace_id)
        await self._enrich_task(task, workspace_id)
        if user_id is not None:
            task.__dict__["running_timer_started_at"] = (
                await self._te_repo.get_running_started_at(task_id, user_id=user_id)
            )
        return task

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        stage_id: uuid.UUID | None = None,
        pipeline_id: uuid.UUID | None = None,
        assignee_user_id: uuid.UUID | None = None,
        owner_user_id: uuid.UUID | None = None,
        priority: str | None = None,
        parent_kind: str | None = None,
        parent_id: uuid.UUID | None = None,
        tag_id: uuid.UUID | None = None,
        due_at_from: datetime.datetime | None = None,
        due_at_to: datetime.datetime | None = None,
        q: str | None = None,
        cursor: str | None = None,
        offset: int | None = None,
        limit: int = 20,
    ) -> TaskListOut:
        filters = dict(
            workspace_id=workspace_id,
            stage_id=stage_id,
            pipeline_id=pipeline_id,
            assignee_user_id=assignee_user_id,
            owner_user_id=owner_user_id,
            priority=priority,
            parent_kind=parent_kind,
            parent_id=parent_id,
            tag_id=tag_id,
            due_at_from=due_at_from,
            due_at_to=due_at_to,
            q=q,
        )
        rows, next_cursor = await self._repo.list(
            cursor=cursor, offset=offset, limit=limit, **filters
        )
        total = await self._repo.count(**filters)
        items = []
        for r in rows:
            await self._enrich_task(r, workspace_id)
            items.append(TaskOut.model_validate(r))
        return TaskListOut(items=items, next_cursor=next_cursor, total=total)

    async def me_today(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        now: datetime.datetime | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> TaskListOut:
        """Tasks assigned to the user, due 'today' (UTC day), not yet completed.

        "Today" is a half-open UTC day-range [00:00, next 00:00). Timezone-aware
        per-user windows are a follow-up; UTC is the documented MVP behavior.
        """
        ref = now or _utcnow()
        day_start = ref.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + datetime.timedelta(days=1)
        rows, next_cursor = await self._repo.me_today(
            workspace_id=workspace_id,
            assignee_user_id=user_id,
            day_start=day_start,
            day_end=day_end,
            cursor=cursor,
            limit=limit,
        )
        items = []
        for r in rows:
            await self._enrich_task(r, workspace_id)
            items.append(TaskOut.model_validate(r))
        return TaskListOut(items=items, next_cursor=next_cursor, total=len(items))

    async def update(
        self,
        task_id: uuid.UUID,
        payload: TaskUpdateIn,
        *,
        workspace_id: uuid.UUID,
        if_match: datetime.datetime | None = None,
        is_manager: bool = False,
        caller_user_id: uuid.UUID | None = None,
    ) -> tuple[Task, list[uuid.UUID]]:
        """Update a task and detect assignee changes for notifications.

        Returns (task, new_notification_ids). new_notification_ids may be empty.
        Callers MUST enqueue fanout POST-COMMIT.
        """
        task = await self._get_or_404(task_id, workspace_id)
        self._check_owner_or_assignee(task, is_manager, caller_user_id)
        await self._check_not_terminal_for_non_manager(task, is_manager)

        updates = payload.model_dump(exclude_unset=True)
        if "priority" in updates and updates["priority"] is not None:
            self._validate_priority(updates["priority"])
        if "recurring_rule" in updates:
            self._validate_recurring_rule(updates["recurring_rule"])
        if "parent_kind" in updates:
            self._validate_parent_kind(updates["parent_kind"])
        if "parent_kind" in updates or "parent_id" in updates:
            # Resolve effective values: the update may change one or both fields.
            effective_kind = updates.get("parent_kind", task.parent_kind)
            effective_id = updates.get("parent_id", task.parent_id)
            await self._validate_parent_exists(effective_kind, effective_id, workspace_id)
        if "stage_id" in updates or "pipeline_id" in updates:
            new_pipeline_id = updates.get("pipeline_id", task.pipeline_id)
            new_stage_id = updates.get("stage_id", task.stage_id)
            await self._validate_stage_in_pipeline(new_pipeline_id, new_stage_id, workspace_id)

        if not updates:
            await self._enrich_task(task, workspace_id)
            return task, []

        # Capture old assignee before applying the update
        old_assignee_id: uuid.UUID | None = task.assignee_user_id

        task = await self._apply_update(task, updates, if_match)
        await self._enrich_task(task, workspace_id)

        # Produce assignment notification if assignee changed to a new non-None non-self value
        new_notif_ids: list[uuid.UUID] = []
        if "assignee_user_id" in updates:
            new_assignee = updates["assignee_user_id"]
            if (
                new_assignee is not None
                and new_assignee != old_assignee_id
                and caller_user_id is not None
            ):
                new_notif_ids = await _notify_task_assigned(
                    self._session,
                    task=task,
                    actor_id=caller_user_id,
                    workspace_id=workspace_id,
                )

        return task, new_notif_ids

    async def _apply_update(
        self, task: Task, updates: dict, if_match: datetime.datetime | None
    ) -> Task:
        if if_match is not None:
            result = await self._repo.update_with_if_match(task, if_match, **updates)
            if result is None:
                raise AppError(
                    "E_CONFLICT",
                    "Task was modified by another request. Fetch the latest version and retry.",
                    status_code=409,
                    extra={"current_updated_at": task.updated_at.isoformat()},
                )
            return result
        return await self._repo.update(task, **updates)

    async def delete(
        self,
        task_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        is_manager: bool = False,
        caller_user_id: uuid.UUID | None = None,
    ) -> None:
        task = await self._get_or_404(task_id, workspace_id)
        self._check_owner_or_assignee(task, is_manager, caller_user_id)

        # Auto-stop any running timer on this task so we don't leave an orphaned
        # running entry occupying the per-user partial-unique slot.
        running = await self._te_repo.get_running_for_task(task_id)
        if running is not None:
            now = _utcnow()
            seconds = int((now - running.started_at).total_seconds())
            await self._te_repo.close_entry(running, ended_at=now, seconds=seconds)
            await self._te_repo.bump_spent(task_id, workspace_id, seconds)

        await self._repo.soft_delete(task)

    # ------------------------------------------------------------------
    # Complete
    # ------------------------------------------------------------------

    async def complete(
        self,
        task_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        if_match: datetime.datetime | None = None,
        is_manager: bool = False,
        caller_user_id: uuid.UUID | None = None,
    ) -> Task:
        task = await self._get_or_404(task_id, workspace_id)
        self._check_owner_or_assignee(task, is_manager, caller_user_id)

        # Guard: cannot complete while any timer is running on this task.
        running = await self._te_repo.get_running_for_task(task_id)
        if running is not None:
            raise AppError(
                "E_TIMER_RUNNING",
                "Stop the running timer before completing this task.",
                status_code=409,
            )

        done_stage = await self._get_done_stage(task.pipeline_id)
        if done_stage is None:
            raise AppError(
                "E_NO_TERMINAL_STAGE",
                "No terminal 'Done' stage found for this task pipeline. "
                "Please configure one at /settings/pipelines.",
                status_code=422,
            )

        updates = {
            "stage_id": done_stage.id,
            "completed_at": _utcnow(),
        }
        task = await self._apply_update(task, updates, if_match)
        await self._enrich_task(task, workspace_id)
        return task

    # ------------------------------------------------------------------
    # Timer
    # ------------------------------------------------------------------

    async def start_timer(
        self,
        task_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> TimerStartOut:
        await self._get_or_404(task_id, workspace_id)
        now = _utcnow()

        # Lock + stop any of the user's running timers (across all tasks).
        running = await self._te_repo.get_running_for_user(user_id, workspace_id)
        auto_stopped: list[AutoStoppedOut] = []
        for entry in running:
            seconds = int((now - entry.started_at).total_seconds())
            await self._te_repo.close_entry(entry, ended_at=now, seconds=seconds)
            await self._te_repo.bump_spent(entry.task_id, workspace_id, seconds)
            auto_stopped.append(
                AutoStoppedOut(task_id=entry.task_id, seconds=seconds, ended_at=now)
            )

        await self._te_repo.create_entry(
            task_id=task_id,
            user_id=user_id,
            workspace_id=workspace_id,
            started_at=now,
        )
        return TimerStartOut(task_id=task_id, started_at=now, auto_stopped=auto_stopped)

    async def stop_timer(
        self,
        task_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> TimerStopOut:
        task = await self._get_or_404(task_id, workspace_id)
        entry = await self._te_repo.get_running_for_task(task_id, user_id=user_id)
        if entry is None:
            raise AppError(
                "E_NO_RUNNING_TIMER",
                "No running timer for this task.",
                status_code=409,
            )
        now = _utcnow()
        seconds = int((now - entry.started_at).total_seconds())
        await self._te_repo.close_entry(entry, ended_at=now, seconds=seconds)
        await self._te_repo.bump_spent(task_id, workspace_id, seconds)
        await self._session.refresh(task)
        return TimerStopOut(
            task_id=task_id,
            ended_at=now,
            seconds=seconds,
            total_spent_seconds=task.spent_seconds,
        )

    # ------------------------------------------------------------------
    # Trash lifecycle (EPIC-16 / STORY-061)
    # ------------------------------------------------------------------

    async def list_trash(
        self,
        workspace_id: uuid.UUID,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Task], int]:
        """Return (items, total) of soft-deleted tasks for this workspace.

        Each row has enough fields to build a TrashItem:
        kind="task", id, label=name, deleted_at, workspace_id.
        """
        return await self._repo.list_soft_deleted(
            workspace_id=workspace_id, limit=limit, offset=offset
        )

    async def restore(
        self,
        task_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> Task:
        """Restore (un-delete) a soft-deleted task.

        Restores ONLY the task row (deleted_at cleared). Children that were
        independently soft-deleted before the task was deleted are intentionally
        left in the trash — they were deleted by user action and must not be
        silently resurrected by a parent restore.
        Records an audit row in the same transaction.
        """
        task = await self._repo.get_soft_deleted(task_id, workspace_id=workspace_id)
        if task is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted task not found", status_code=404)

        task = await self._repo.restore_row(task)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="task.restored",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="task",
            resource_id=str(task_id),
        )
        return task

    async def purge(
        self,
        task_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Mark a trashed task as purged (sets purged_at). Does NOT delete from DB."""
        task = await self._repo.get_soft_deleted(task_id, workspace_id=workspace_id)
        if task is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted task not found", status_code=404)
        await self._repo.purge_row(task)
        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="task.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="task",
            resource_id=str(task_id),
        )

    async def hard_delete(
        self,
        task_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Permanently delete a soft-deleted task and cascade-delete its activities.

        Order: delete child activities first (FK-safe), then delete the task.
        TaskTimeEntry rows are cascade-deleted by the DB FK (ondelete=CASCADE).
        attachment_links rows for these activities become orphans handled by
        the existing orphan-purge worker — no cross-module SQL is issued here.
        Records an audit row in the same transaction.
        """
        task = await self._repo.get_soft_deleted(task_id, workspace_id=workspace_id)
        if task is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted task not found", status_code=404)

        # Cascade: hard-delete child activities first
        from app.modules.activity.service import ActivityService
        activity_svc = ActivityService(self._session)
        await activity_svc.hard_delete_cascade_for_parent(
            workspace_id=workspace_id,
            parent_kind="task",
            parent_id=task_id,
        )

        await self._repo.hard_delete_row(task)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="task.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="task",
            resource_id=str(task_id),
        )

    async def restore_cascade_for_parent(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> None:
        """Restore all soft-deleted tasks whose parent is (parent_kind, parent_id).

        Called by deal service during its cascade-restore. Each task's own
        child activities are also cascade-restored via ActivityService.
        No per-task audit rows — the parent deal's audit covers the operation.
        """
        from app.modules.activity.service import ActivityService
        activity_svc = ActivityService(self._session)

        tasks = await self._repo.list_soft_deleted_for_parent(
            workspace_id=workspace_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
        )
        for task in tasks:
            await self._repo.restore_row(task)
            await activity_svc.restore_cascade_for_parent(
                workspace_id=workspace_id,
                parent_kind="task",
                parent_id=task.id,
            )

    async def hard_delete_cascade_for_parent(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
    ) -> None:
        """Hard-delete all soft-deleted tasks whose parent is (parent_kind, parent_id).

        Called by deal service during its cascade hard-delete. Each task's own
        child activities are also cascade-deleted before the task row is removed.
        """
        from app.modules.activity.service import ActivityService
        activity_svc = ActivityService(self._session)

        tasks = await self._repo.list_soft_deleted_for_parent(
            workspace_id=workspace_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
        )
        for task in tasks:
            await activity_svc.hard_delete_cascade_for_parent(
                workspace_id=workspace_id,
                parent_kind="task",
                parent_id=task.id,
            )
            await self._repo.hard_delete_row(task)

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
            pipelines = await repo.list(workspace_id=workspace_id, kind="task")
            pipeline = next(
                (p for p in pipelines if p.is_default), pipelines[0] if pipelines else None
            )
            if pipeline is None:
                raise AppError(
                    "E_NOT_FOUND",
                    "No task pipeline found for this workspace. "
                    "Please configure one at /settings/pipelines.",
                    status_code=404,
                )

        stages = sorted(
            [s for s in pipeline.stages if s.deleted_at is None],
            key=lambda s: s.position,
        )

        board_stages: list[BoardStageOut] = []
        for stage in stages:
            tasks, stage_next_cursor = await self._repo.board_tasks_for_pipeline(
                workspace_id=workspace_id,
                pipeline_id=pipeline.id,
                stage_id=stage.id,
                limit=50,
            )
            task_outs: list[TaskOut] = []
            for t in tasks:
                await self._enrich_task(t, workspace_id)
                task_outs.append(TaskOut.model_validate(t))
            board_stages.append(
                BoardStageOut(
                    id=stage.id,
                    name=stage.name,
                    color=stage.color,
                    tasks=task_outs,
                    next_cursor=stage_next_cursor,
                )
            )
        return BoardOut(stages=board_stages)

    # ------------------------------------------------------------------
    # EPIC-21 / STORY-074 T4 — Report builder aggregation
    # ------------------------------------------------------------------

    async def aggregate(
        self,
        spec: AggregationSpec,
        *,
        ws_tz: str = "UTC",
    ) -> tuple[list[AggRow], AggTotals]:
        """Delegate to TaskRepository.aggregate().

        ``ws_tz`` is an IANA timezone string the caller resolves from
        WorkspaceService.get_workspace_timezone_currency() before calling here.
        """
        return await self._repo.aggregate(spec, ws_tz=ws_tz)
