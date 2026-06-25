from __future__ import annotations

import base64
import datetime
import uuid
from typing import Optional

from sqlalchemy import Select, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.tag.models import RecordTag
from app.modules.task.models import Task, TaskTimeEntry


def _encode_cursor(value: str, task_id: uuid.UUID) -> str:
    raw = f"{value}|{task_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    value, id_str = raw.rsplit("|", 1)
    return value, uuid.UUID(id_str)


class TaskRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        name: str,
        **fields,
    ) -> Task:
        task = Task(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            name=name,
            **fields,
        )
        self._session.add(task)
        await self._session.flush()
        return task

    async def get(self, task_id: uuid.UUID, *, workspace_id: uuid.UUID) -> Task | None:
        result = await self._session.execute(
            select(Task).where(
                Task.id == task_id,
                Task.workspace_id == workspace_id,
                Task.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _apply_filters(
        stmt: Select,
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
    ) -> Select:
        stmt = stmt.where(
            Task.workspace_id == workspace_id,
            Task.deleted_at.is_(None),
        )
        if stage_id:
            stmt = stmt.where(Task.stage_id == stage_id)
        if pipeline_id:
            stmt = stmt.where(Task.pipeline_id == pipeline_id)
        if assignee_user_id:
            stmt = stmt.where(Task.assignee_user_id == assignee_user_id)
        if owner_user_id:
            stmt = stmt.where(Task.owner_user_id == owner_user_id)
        if priority:
            stmt = stmt.where(Task.priority == priority)
        if parent_kind:
            stmt = stmt.where(Task.parent_kind == parent_kind)
        if parent_id:
            stmt = stmt.where(Task.parent_id == parent_id)
        if tag_id:
            stmt = stmt.where(
                Task.id.in_(
                    select(RecordTag.record_id).where(
                        RecordTag.tag_id == tag_id,
                        RecordTag.record_kind == "task",
                        RecordTag.workspace_id == workspace_id,
                    )
                )
            )
        if due_at_from is not None:
            stmt = stmt.where(Task.due_at >= due_at_from)
        if due_at_to is not None:
            stmt = stmt.where(Task.due_at <= due_at_to)
        return stmt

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
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[Task], Optional[str]]:
        stmt: Select = self._apply_filters(
            select(Task),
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
        )

        if cursor:
            pivot_val, pivot_id = _decode_cursor(cursor)
            pivot_ts = datetime.datetime.fromisoformat(pivot_val)
            stmt = stmt.where(
                or_(
                    Task.updated_at < pivot_ts,
                    (Task.updated_at == pivot_ts) & (Task.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Task.updated_at.desc(), Task.id.desc())
        stmt = stmt.limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        next_cursor: Optional[str] = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.updated_at.isoformat(), last.id)
        return rows, next_cursor

    async def count(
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
    ) -> int:
        stmt = self._apply_filters(
            select(func.count()).select_from(Task),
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
        )
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def me_today(
        self,
        *,
        workspace_id: uuid.UUID,
        assignee_user_id: uuid.UUID,
        day_start: datetime.datetime,
        day_end: datetime.datetime,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[Task], Optional[str]]:
        """Tasks assigned to the user, not completed, due within [day_start, day_end)."""
        stmt = select(Task).where(
            Task.workspace_id == workspace_id,
            Task.deleted_at.is_(None),
            Task.assignee_user_id == assignee_user_id,
            Task.completed_at.is_(None),
            Task.due_at >= day_start,
            Task.due_at < day_end,
        )
        if cursor:
            pivot_val, pivot_id = _decode_cursor(cursor)
            pivot_ts = datetime.datetime.fromisoformat(pivot_val)
            stmt = stmt.where(
                or_(
                    Task.updated_at < pivot_ts,
                    (Task.updated_at == pivot_ts) & (Task.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Task.updated_at.desc(), Task.id.desc()).limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        next_cursor: Optional[str] = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.updated_at.isoformat(), last.id)
        return rows, next_cursor

    async def update(self, task: Task, **fields) -> Task:
        for key, value in fields.items():
            setattr(task, key, value)
        task.updated_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()
        return task

    async def update_with_if_match(
        self,
        task: Task,
        if_match: datetime.datetime,
        **fields,
    ) -> Task | None:
        """Atomic optimistic-concurrency guard (mirrors DealRepository)."""
        now = datetime.datetime.now(datetime.UTC)
        set_values = {key: value for key, value in fields.items()}
        set_values["updated_at"] = now

        stmt = (
            update(Task)
            .where(
                Task.id == task.id,
                Task.workspace_id == task.workspace_id,
                Task.updated_at == if_match,
            )
            .values(**set_values)
            .returning(Task)
        )
        result = await self._session.execute(stmt)
        row = result.scalar_one_or_none()
        if row is None:
            return None
        await self._session.refresh(task)
        return task

    async def soft_delete(self, task: Task) -> None:
        task.deleted_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()

    # ------------------------------------------------------------------
    # Trash lifecycle (EPIC-16 / STORY-061)
    # ------------------------------------------------------------------

    async def list_soft_deleted(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Task], int]:
        """Return (rows, total) for soft-deleted tasks in this workspace."""
        count_stmt = (
            select(func.count())
            .select_from(Task)
            .where(
                Task.workspace_id == workspace_id,
                Task.deleted_at.is_not(None),
                Task.purged_at.is_(None),
            )
        )
        total_result = await self._session.execute(count_stmt)
        total = total_result.scalar_one()

        stmt = (
            select(Task)
            .where(
                Task.workspace_id == workspace_id,
                Task.deleted_at.is_not(None),
                Task.purged_at.is_(None),
            )
            .order_by(Task.deleted_at.desc(), Task.id.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        return rows, total

    async def list_soft_deleted_for_parent(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
    ) -> list[Task]:
        """Return all soft-deleted tasks for a given parent (used by cascade restore/purge)."""
        result = await self._session.execute(
            select(Task).where(
                Task.workspace_id == workspace_id,
                Task.parent_kind == parent_kind,
                Task.parent_id == parent_id,
                Task.deleted_at.is_not(None),
            )
        )
        return list(result.scalars().all())

    async def get_soft_deleted(
        self, task_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Task | None:
        """Fetch a soft-deleted, not-yet-purged task by id."""
        result = await self._session.execute(
            select(Task).where(
                Task.id == task_id,
                Task.workspace_id == workspace_id,
                Task.deleted_at.is_not(None),
                Task.purged_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def restore_row(self, task: Task) -> Task:
        """Clear deleted_at to un-delete this task."""
        task.deleted_at = None
        await self._session.flush()
        return task

    async def purge_row(self, task: Task) -> None:
        """Set purged_at to mark this task as purged (not visible in trash). Never hard-deletes."""
        task.purged_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()

    async def hard_delete_row(self, task: Task) -> None:
        """Permanently DELETE the task row from the database.

        TaskTimeEntry rows cascade-delete via FK ondelete="CASCADE".
        """
        await self._session.delete(task)
        await self._session.flush()

    async def board_tasks_for_pipeline(
        self,
        *,
        workspace_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[Task], Optional[str]]:
        stmt = select(Task).where(
            Task.workspace_id == workspace_id,
            Task.pipeline_id == pipeline_id,
            Task.stage_id == stage_id,
            Task.deleted_at.is_(None),
        )
        if cursor:
            pivot_val, pivot_id = _decode_cursor(cursor)
            pivot_ts = datetime.datetime.fromisoformat(pivot_val)
            stmt = stmt.where(
                or_(
                    Task.updated_at < pivot_ts,
                    (Task.updated_at == pivot_ts) & (Task.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Task.updated_at.desc(), Task.id.desc()).limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        next_cursor: Optional[str] = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.updated_at.isoformat(), last.id)
        return rows, next_cursor


class TaskTimeEntryRepository:
    """Time-entry data access. Running entry = ended_at IS NULL."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_running_for_user(
        self, user_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> list[TaskTimeEntry]:
        """All running entries for the user, row-locked (SELECT ... FOR UPDATE).

        The lock serializes concurrent timer starts/stops for the same user.
        """
        result = await self._session.execute(
            select(TaskTimeEntry)
            .where(
                TaskTimeEntry.user_id == user_id,
                TaskTimeEntry.workspace_id == workspace_id,
                TaskTimeEntry.ended_at.is_(None),
            )
            .with_for_update()
        )
        return list(result.scalars().all())

    async def get_running_for_task(
        self,
        task_id: uuid.UUID,
        *,
        user_id: uuid.UUID | None = None,
    ) -> TaskTimeEntry | None:
        stmt = select(TaskTimeEntry).where(
            TaskTimeEntry.task_id == task_id,
            TaskTimeEntry.ended_at.is_(None),
        )
        if user_id is not None:
            stmt = stmt.where(TaskTimeEntry.user_id == user_id)
        stmt = stmt.with_for_update().order_by(TaskTimeEntry.started_at.desc()).limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_running_started_at(
        self, task_id: uuid.UUID, *, user_id: uuid.UUID
    ) -> datetime.datetime | None:
        """started_at of the user's running entry on this task; None if none.

        Read-only (no row lock) — safe to call from GET endpoints. Use
        get_running_for_task when you intend to mutate the entry.
        """
        result = await self._session.execute(
            select(TaskTimeEntry.started_at)
            .where(
                TaskTimeEntry.task_id == task_id,
                TaskTimeEntry.user_id == user_id,
                TaskTimeEntry.ended_at.is_(None),
            )
            .order_by(TaskTimeEntry.started_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def create_entry(
        self,
        *,
        task_id: uuid.UUID,
        user_id: uuid.UUID,
        workspace_id: uuid.UUID,
        started_at: datetime.datetime,
    ) -> TaskTimeEntry:
        entry = TaskTimeEntry(
            task_id=task_id,
            user_id=user_id,
            workspace_id=workspace_id,
            started_at=started_at,
        )
        self._session.add(entry)
        await self._session.flush()
        return entry

    async def close_entry(
        self,
        entry: TaskTimeEntry,
        *,
        ended_at: datetime.datetime,
        seconds: int,
    ) -> TaskTimeEntry:
        entry.ended_at = ended_at
        entry.seconds = seconds
        await self._session.flush()
        return entry

    async def bump_spent(
        self,
        task_id: uuid.UUID,
        workspace_id: uuid.UUID,
        delta_seconds: int,
    ) -> None:
        """Atomic increment of tasks.spent_seconds (no read-modify-write)."""
        await self._session.execute(
            update(Task)
            .where(Task.id == task_id, Task.workspace_id == workspace_id)
            .values(
                spent_seconds=Task.spent_seconds + delta_seconds,
                updated_at=datetime.datetime.now(datetime.timezone.utc),
            )
        )
        await self._session.flush()
