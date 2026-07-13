from __future__ import annotations

import datetime
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import has_permission, require
from app.core.security import AccessClaims
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.models import User
from app.modules.custom_field.service import CustomFieldService
from app.modules.notification.service import enqueue_fanout
from app.modules.search.service import enqueue_search_index
from app.modules.task.events import (
    TASK_ASSIGNED,
    TASK_COMPLETED,
    TASK_CREATED,
    TASK_DELETED,
    TASK_STAGE_CHANGED,
    TASK_TIMER_STARTED,
    TASK_TIMER_STOPPED,
    TASK_UPDATED,
)
from app.modules.task.schemas import (
    BoardOut,
    TaskCreateIn,
    TaskListOut,
    TaskOut,
    TaskUpdateIn,
    TimerStartOut,
    TimerStopOut,
)
from app.modules.task.service import TaskService
from app.workers.tasks.calendar_sync import enqueue_task_sync
from app.workers.tasks.recurring_tasks import enqueue_spawn_next_occurrence

router = APIRouter(prefix="/tasks", tags=["tasks"])


async def _audit(
    session: AsyncSession,
    claims: AccessClaims,
    user: User,
    action: str,
    task_id: uuid.UUID | str,
    metadata: dict | None = None,
) -> None:
    await AuditLogService(session).record(
        action=action,
        organization_id=uuid.UUID(claims.org_id),
        user_id=user.id,
        resource_type="task",
        resource_id=str(task_id),
        metadata=metadata,
    )


def _parse_if_match(if_match: str | None) -> datetime.datetime | None:
    if if_match is None:
        return None
    try:
        return datetime.datetime.fromisoformat(if_match)
    except (ValueError, TypeError) as exc:
        raise AppError(
            "E_INVALID_IF_MATCH",
            "If-Match header must be a valid ISO 8601 datetime string",
            status_code=400,
        ) from exc


def _is_manager(claims: AccessClaims) -> bool:
    return has_permission(claims.roles, "update:task:workspace")


@router.get(
    "",
    response_model=TaskListOut,
    dependencies=[require("read:task:workspace")],
)
async def list_tasks(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    stage_id: uuid.UUID | None = Query(default=None),
    pipeline_id: uuid.UUID | None = Query(default=None),
    assignee_user_id: uuid.UUID | None = Query(default=None),
    owner_user_id: uuid.UUID | None = Query(default=None),
    priority: str | None = Query(default=None),
    parent_kind: str | None = Query(default=None),
    parent_id: uuid.UUID | None = Query(default=None),
    tag_id: uuid.UUID | None = Query(default=None),
    due_at_from: datetime.datetime | None = Query(default=None),
    due_at_to: datetime.datetime | None = Query(default=None),
    q: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    # Numbered-page pagination: 0-based row offset. Mutually exclusive with cursor.
    offset: int | None = Query(default=None, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
) -> TaskListOut:
    svc = TaskService(session)
    return await svc.list(
        workspace_id=uuid.UUID(claims.workspace_id),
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
        cursor=cursor,
        offset=offset,
        limit=limit,
    )


@router.post(
    "",
    response_model=TaskOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("create:task")],
)
async def create_task(
    payload: TaskCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> TaskOut:
    svc = TaskService(session)
    task, new_notif_ids = await svc.create(
        payload,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        owner_user_id=user.id,
    )
    await CustomFieldService(session).apply_for_create(
        workspace_id=uuid.UUID(claims.workspace_id),
        record_kind="task",
        record_id=task.id,
        supplied=payload.custom_fields,
    )
    await _audit(session, claims, user, TASK_CREATED, task.id, {"name": task.name})
    if task.assignee_user_id is not None:
        await _audit(
            session, claims, user, TASK_ASSIGNED, task.id,
            {"assignee_user_id": str(task.assignee_user_id)},
        )
    await session.commit()
    # Enqueue fan-out AFTER commit so the worker sees the committed rows.
    enqueue_fanout(new_notif_ids)
    enqueue_search_index("task", task.id, uuid.UUID(claims.workspace_id), "upsert")
    # EPIC-19 / STORY-072 (T9) — outbound Google Calendar sync. The worker
    # re-resolves the task fresh and independently decides create/update/
    # no-op, so this is a cheap unconditional trigger, not a correctness gate.
    enqueue_task_sync(task.id, uuid.UUID(claims.workspace_id), uuid.UUID(claims.org_id))
    return TaskOut.model_validate(task)


@router.get(
    "/board",
    response_model=BoardOut,
    dependencies=[require("read:task:workspace")],
)
async def get_board(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    pipeline_id: uuid.UUID | None = Query(default=None),
) -> BoardOut:
    svc = TaskService(session)
    return await svc.board(
        workspace_id=uuid.UUID(claims.workspace_id),
        pipeline_id=pipeline_id,
    )


@router.get(
    "/me/today",
    response_model=TaskListOut,
    dependencies=[require("read:task:workspace")],
)
async def my_today(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
) -> TaskListOut:
    svc = TaskService(session)
    return await svc.me_today(
        workspace_id=uuid.UUID(claims.workspace_id),
        user_id=user.id,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/{task_id}",
    response_model=TaskOut,
    dependencies=[require("read:task:workspace")],
)
async def get_task(
    task_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> TaskOut:
    svc = TaskService(session)
    task = await svc.get(
        task_id,
        workspace_id=uuid.UUID(claims.workspace_id),
        user_id=user.id,
    )
    return TaskOut.model_validate(task)


@router.patch(
    "/{task_id}",
    response_model=TaskOut,
    responses={409: {"description": "Conflict — task was updated by another request."}},
    dependencies=[require("update:task:own")],
)
async def update_task(
    task_id: uuid.UUID,
    payload: TaskUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> TaskOut:
    ws = uuid.UUID(claims.workspace_id)
    svc = TaskService(session)
    parsed_if_match = _parse_if_match(if_match)

    updates = payload.model_dump(exclude_unset=True)
    stage_changed = "stage_id" in updates
    assignee_changing = "assignee_user_id" in updates

    # Capture the old assignee before the update so we can detect a real change.
    old_assignee_id: uuid.UUID | None = None
    if assignee_changing:
        existing = await svc.get(task_id, workspace_id=ws)
        old_assignee_id = existing.assignee_user_id

    task, new_notif_ids = await svc.update(
        task_id,
        payload,
        workspace_id=ws,
        if_match=parsed_if_match,
        is_manager=_is_manager(claims),
        caller_user_id=user.id,
    )

    action = TASK_STAGE_CHANGED if stage_changed else TASK_UPDATED
    await _audit(session, claims, user, action, task_id, {"fields": sorted(updates.keys())})
    # EPIC-19 / STORY-072 (M1 fix) — captured here (pre-commit, alongside the
    # audit check) so the OLD assignee's Google Calendar event can be force-
    # removed post-commit below. A live task's outbound sync always re-reads
    # the CURRENT assignee fresh, so a bare enqueue_task_sync(task_id, ...)
    # never sees the old assignee again once reassigned — without this, A's
    # event would be orphaned on a reassignment/unassignment (A -> B or
    # A -> None).
    reassigned_from_id: uuid.UUID | None = None
    if assignee_changing:
        new_assignee = updates["assignee_user_id"]
        if new_assignee != old_assignee_id:
            await _audit(
                session, claims, user, TASK_ASSIGNED, task_id,
                {"assignee_user_id": str(new_assignee) if new_assignee is not None else None},
            )
            if old_assignee_id is not None:
                reassigned_from_id = old_assignee_id
    await session.commit()
    # Enqueue fan-out AFTER commit so the worker sees the committed rows.
    enqueue_fanout(new_notif_ids)
    enqueue_search_index("task", task_id, ws, "upsert")
    # EPIC-19 / STORY-072 (T9) — outbound Google Calendar sync (see create_task).
    # Reconciles the CURRENT (new) assignee only.
    enqueue_task_sync(task_id, ws, uuid.UUID(claims.org_id))
    if reassigned_from_id is not None:
        # EPIC-19 / STORY-072 (M1 fix) — a SEPARATE, dedicated removal-only
        # enqueue for the OLD assignee (see CalendarService.sync_outbound's
        # remove_user_id branch / remove_outbound_for_user). Never combined
        # with the normal enqueue above.
        enqueue_task_sync(
            task_id, ws, uuid.UUID(claims.org_id), remove_user_id=reassigned_from_id
        )
    return TaskOut.model_validate(task)


@router.delete(
    "/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("delete:task:own")],
)
async def delete_task(
    task_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    ws = uuid.UUID(claims.workspace_id)
    svc = TaskService(session)
    # EPIC-19 / STORY-072 (T9) — capture the assignee BEFORE the soft-delete.
    # TaskService.get() always filters deleted_at IS NULL, so once this
    # commits the outbound-sync worker can no longer re-resolve the assignee
    # from the task itself; thread it through explicitly instead (mirrors
    # update_task's old_assignee_id capture above — stays entirely within
    # the task module's own boundary).
    existing = await svc.get(task_id, workspace_id=ws)
    assignee_user_id = existing.assignee_user_id
    await svc.delete(
        task_id,
        workspace_id=ws,
        is_manager=_is_manager(claims),
        caller_user_id=user.id,
    )
    await _audit(session, claims, user, TASK_DELETED, task_id)
    await session.commit()
    enqueue_search_index("task", task_id, ws, "delete")
    enqueue_task_sync(
        task_id, ws, uuid.UUID(claims.org_id), assignee_user_id=assignee_user_id
    )


@router.post(
    "/{task_id}/complete",
    response_model=TaskOut,
    responses={409: {"description": "Conflict, or a timer is still running (E_TIMER_RUNNING)."}},
    dependencies=[require("update:task:own")],
)
async def complete_task(
    task_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> TaskOut:
    ws = uuid.UUID(claims.workspace_id)
    svc = TaskService(session)
    parsed_if_match = _parse_if_match(if_match)

    task = await svc.complete(
        task_id,
        workspace_id=ws,
        if_match=parsed_if_match,
        is_manager=_is_manager(claims),
        caller_user_id=user.id,
    )
    await _audit(session, claims, user, TASK_COMPLETED, task_id)
    await _audit(
        session, claims, user, TASK_STAGE_CHANGED, task_id,
        {"fields": ["stage_id", "completed_at"]},
    )
    await session.commit()
    enqueue_search_index("task", task_id, ws, "upsert")
    # EPIC-19 / STORY-072 (T9) — outbound Google Calendar sync (see create_task).
    enqueue_task_sync(task_id, ws, uuid.UUID(claims.org_id))
    # EPIC-19 / STORY-073 (T4) — spawn-on-complete. Only enqueue when this
    # task is an active recurring series anchored to completion (spawn-on-due
    # series are picked up by the tasks.recurrence_due_sweep beat entry
    # instead). The worker independently re-validates recurrence_enabled /
    # recurring_rule and is idempotent, so this is a cheap pre-filter, not a
    # correctness requirement.
    if (
        task.recurring_rule
        and task.recurrence_enabled
        and task.recurrence_spawn_on == "completed_at"
    ):
        enqueue_spawn_next_occurrence(task_id, ws, uuid.UUID(claims.org_id))
    return TaskOut.model_validate(task)


@router.post(
    "/{task_id}/timer/start",
    response_model=TimerStartOut,
    dependencies=[require("update:task:own")],
)
async def start_timer(
    task_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> TimerStartOut:
    svc = TaskService(session)
    try:
        result = await svc.start_timer(
            task_id,
            workspace_id=uuid.UUID(claims.workspace_id),
            user_id=user.id,
        )
    except IntegrityError as exc:
        # Partial-unique on (user_id) WHERE ended_at IS NULL: a concurrent start
        # already opened a running entry for this user.
        await session.rollback()
        raise AppError(
            "E_TIMER_RACE",
            "Another timer was started concurrently. Retry after refreshing.",
            status_code=409,
        ) from exc
    await _audit(session, claims, user, TASK_TIMER_STARTED, task_id)
    await session.commit()
    return result


@router.post(
    "/{task_id}/timer/stop",
    response_model=TimerStopOut,
    dependencies=[require("update:task:own")],
)
async def stop_timer(
    task_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> TimerStopOut:
    svc = TaskService(session)
    result = await svc.stop_timer(
        task_id,
        workspace_id=uuid.UUID(claims.workspace_id),
        user_id=user.id,
    )
    await _audit(
        session, claims, user, TASK_TIMER_STOPPED, task_id,
        {"seconds": result.seconds},
    )
    await session.commit()
    return result
