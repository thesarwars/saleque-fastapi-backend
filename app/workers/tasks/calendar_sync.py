"""Celery tasks: Google Calendar sync (EPIC-19 / STORY-072, T9 outbound + T10 inbound).

Task inventory
--------------
calendar.sync_task_outbound  — idempotently mirror ONE task's ``due_at`` onto
                                its assignee's Google Calendar (create /
                                update / remove depending on task state). See
                                ``CalendarService.sync_outbound`` for the full
                                decision tree.
calendar.poll_calendar_inbound — sweep EVERY connected user and reconcile
                                inbound Google Calendar changes (deletions,
                                updates, persistent-401 auto-disconnect). See
                                ``CalendarService.poll_inbound`` for the full
                                decision tree. Scheduled via
                                ``app/workers/schedules.py``
                                (``calendar-poll-inbound-every-10-minutes``).

Worker RLS pattern (R4 — mirrors ``recurring_tasks.spawn_next_occurrence``)
------------------------------------------------------------------------------
- Uses ``worker_session_factory`` (NullPool) — NEVER the pooled web session
  factory (a pooled connection bound to a previous, now-closed event loop
  would raise once reused by the next ``asyncio.run`` task).
- ``apply_session_rls(session, RlsContext(bypass=True))`` is called INSIDE
  ``session.begin()`` because ``SET LOCAL`` does not survive across the
  ``asyncio.run`` boundary (ADR-0005).
- ``set_rls_bypass(True)`` is REQUIRED here specifically because this worker
  touches ``calendar_connections`` (USER-scoped RLS policy) TOGETHER WITH
  ``calendar_events_sync`` + ``tasks`` (WORKSPACE-scoped RLS policy, and
  ``tasks``/``task_time_entries`` now run under FORCE ROW LEVEL SECURITY —
  migration 029, R2) in ONE session — no single non-bypass RLS context can
  satisfy both policy shapes at once. Bypass disables the DB-level policy
  entirely, so every query underneath (via ``TaskService`` /
  ``CalendarConnectionRepository`` / ``CalendarEventSyncRepository``) filters
  EXPLICITLY on ``user_id`` (assignee) and/or ``workspace_id`` (task
  workspace) instead — that explicit filtering, not the RLS policy, is what
  actually enforces isolation under bypass here. Never rely on implicit
  context.
- A FRESH ``worker_redis()`` client is used for the ``CalendarService``
  constructor (never ``get_redis()``'s web-process singleton, which is bound
  to a previous, now-closed event loop) and is always closed in ``finally``
  — mirrors ``notifications._deliver_push``. ``sync_outbound`` itself does
  not touch Redis, but ``CalendarService.__init__`` eagerly falls back to
  ``get_redis()`` when no client is supplied, so an explicit fresh client
  must always be passed here regardless.

Outbound-sync trigger (fork 5)
--------------------------------
``enqueue_task_sync`` is called POST-COMMIT from
``app/modules/task/api/internal.py`` on task create / update / complete /
delete — mirroring the existing ``enqueue_fanout`` / ``enqueue_search_index``
/ ``enqueue_spawn_next_occurrence`` precedent. The worker itself re-validates
task state (deleted/completed/due_at-cleared -> remove, otherwise upsert) and
is idempotent (see ``CalendarService.sync_outbound``'s docstring), so a
caller that enqueues a bit too eagerly, or replays an enqueue, is still safe.
``enqueue_task_sync`` never raises — a Celery/broker hiccup must never break
a task create/update/complete/delete request.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import TYPE_CHECKING

from app.core.redis import worker_redis
from app.db.rls import RlsContext, apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.modules.calendar.service import CalendarService
from app.workers.celery_app import celery_app

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger(__name__)


@celery_app.task(
    name="calendar.sync_task_outbound",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def sync_task_outbound(
    self,
    task_id: str,
    workspace_id: str,
    organization_id: str,
    assignee_user_id: str | None = None,
    remove_user_id: str | None = None,
) -> dict:
    """Idempotently mirror one task's ``due_at`` onto its assignee's Google Calendar.

    ``assignee_user_id`` is an OPTIONAL fallback supplied ONLY by the task
    API's delete route (captured BEFORE the soft-delete, since a deleted task
    is no longer visible via ``TaskService.get()``, which always filters
    ``deleted_at IS NULL``). Create/update/complete enqueues omit it — the
    worker re-resolves the assignee fresh from the still-live task instead,
    so it never races a reassignment that happened after the enqueue.

    ``remove_user_id`` (M1 fix) is an OPTIONAL, MUTUALLY EXCLUSIVE alternative
    to the normal sync: when supplied, this run does ONLY a force-removal of
    that specific user's ``(task, user)`` mapping + Google event — see
    ``CalendarService.sync_outbound``'s ``remove_user_id`` branch /
    ``CalendarService.remove_outbound_for_user``. The task API's update route
    enqueues this as a SEPARATE call (never combined with
    ``assignee_user_id``) to clean up the OLD assignee's Google event after a
    reassignment/unassignment, IN ADDITION to the normal current-assignee
    enqueue. See ``CalendarService.sync_outbound`` for the full decision tree.
    """
    return asyncio.run(
        _sync_task_outbound_async(
            task_id=task_id,
            workspace_id=workspace_id,
            organization_id=organization_id,
            assignee_user_id=assignee_user_id,
            remove_user_id=remove_user_id,
            task=self,
        )
    )


async def _sync_task_outbound_async(
    *,
    task_id: str,
    workspace_id: str,
    organization_id: str,
    assignee_user_id: str | None = None,
    remove_user_id: str | None = None,
    settings: Settings | None = None,
    task=None,  # noqa: ANN001
) -> dict:
    tid = uuid.UUID(task_id)
    ws_uuid = uuid.UUID(workspace_id)
    org_uuid = uuid.UUID(organization_id)
    assignee_uuid = uuid.UUID(assignee_user_id) if assignee_user_id else None
    remove_uuid = uuid.UUID(remove_user_id) if remove_user_id else None

    token = set_rls_bypass(True)
    # Fresh, event-loop-scoped Redis client (see module docstring) — always
    # closed below, even though sync_outbound itself never touches it.
    redis_client = worker_redis()
    try:
        async with worker_session_factory() as session, session.begin():
            # CRITICAL: apply RLS INSIDE the transaction — SET LOCAL does not
            # survive across the asyncio.run() boundary (ADR-0005).
            await apply_session_rls(session, RlsContext(bypass=True))

            svc = CalendarService(session, settings=settings, redis=redis_client)
            await svc.sync_outbound(
                task_id=tid,
                workspace_id=ws_uuid,
                organization_id=org_uuid,
                assignee_user_id=assignee_uuid,
                remove_user_id=remove_uuid,
            )
        return {"synced": True, "task_id": task_id}
    except Exception as exc:
        logger.exception(
            "calendar.sync_task_outbound: error task=%s ws=%s: %s",
            task_id,
            workspace_id,
            exc,
        )
        if task is not None:
            raise task.retry(exc=exc) from exc
        raise
    finally:
        await redis_client.aclose()
        reset_rls_context(token)


def enqueue_task_sync(
    task_id: uuid.UUID | str,
    workspace_id: uuid.UUID | str,
    organization_id: uuid.UUID | str,
    *,
    assignee_user_id: uuid.UUID | str | None = None,
    remove_user_id: uuid.UUID | str | None = None,
) -> None:
    """Enqueue the outbound Google Calendar sync Celery task.

    Module-level so it can be called POST-COMMIT by API handlers (mirrors
    ``notification.service.enqueue_fanout`` / ``search.service.enqueue_search_index``
    / ``recurring_tasks.enqueue_spawn_next_occurrence``). Called from
    ``app/modules/task/api/internal.py`` on task create / update / complete /
    delete.

    Never raises: a broker/Celery failure here must never break the task
    request it is attached to — best-effort, logged and swallowed.
    ``assignee_user_id`` should only be supplied by the delete route (see
    ``sync_task_outbound``'s docstring for why).

    ``remove_user_id`` (M1 fix) is MUTUALLY EXCLUSIVE with
    ``assignee_user_id`` — supply it for a SEPARATE, dedicated removal-only
    enqueue that force-cleans up ONE specific user's Google event/mapping
    (used by the task API's update route to clean up the OLD assignee on a
    reassignment/unassignment, called IN ADDITION to a normal
    ``enqueue_task_sync(task_id, ws, org)`` call for the new assignee — never
    combined into a single call).
    """
    try:
        sync_task_outbound.delay(
            str(task_id),
            str(workspace_id),
            str(organization_id),
            str(assignee_user_id) if assignee_user_id is not None else None,
            str(remove_user_id) if remove_user_id is not None else None,
        )
    except Exception:  # noqa: BLE001 — best-effort enqueue, never break the caller
        logger.warning(
            "calendar.enqueue_task_sync: failed to enqueue task=%s (swallowed)",
            task_id,
        )


# ---------------------------------------------------------------------------
# Inbound sync (T10)
# ---------------------------------------------------------------------------


@celery_app.task(
    name="calendar.poll_calendar_inbound",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def poll_calendar_inbound(self) -> dict:
    """Sweep every connected user and reconcile inbound Google Calendar changes.

    Scheduled by ``app/workers/schedules.py``
    (``calendar-poll-inbound-every-10-minutes``); see
    ``CalendarService.poll_inbound`` for the full per-connection decision
    tree (deletions, most-recent-wins updates + conflict logging, persistent-
    401 auto-disconnect + notify).
    """
    return asyncio.run(_poll_calendar_inbound_async(task=self))


async def _poll_calendar_inbound_async(
    *,
    settings: Settings | None = None,
    task=None,  # noqa: ANN001
) -> dict:
    """Same R4 worker-RLS discipline as ``_sync_task_outbound_async`` above.

    ``set_rls_bypass(True)`` + ``apply_session_rls`` INSIDE ``session.begin()``
    (SET LOCAL does not survive the ``asyncio.run`` boundary — ADR-0005);
    ``worker_session_factory`` (NullPool); a fresh ``worker_redis()`` client
    for the ``CalendarService`` constructor (never the web-process
    ``get_redis()`` singleton).

    ``CalendarService.poll_inbound()`` never enqueues Celery tasks itself —
    it returns any newly-created ``calendar.disconnected`` notification ids
    (so this worker, which owns the transaction boundary, can call
    ``enqueue_fanout(...)`` POST-COMMIT, mirroring the task API route's
    ``enqueue_fanout(new_notif_ids)`` call after ``await session.commit()``)
    AND any recurring-task spawn candidates completed via an inbound
    deletion (review-gate FIX 2 — same POST-COMMIT pattern, via
    ``enqueue_spawn_next_occurrence``; see
    ``CalendarService._handle_inbound_deletion``).
    """
    token = set_rls_bypass(True)
    redis_client = worker_redis()
    try:
        new_notification_ids: list[uuid.UUID] = []
        spawn_candidates: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID]] = []
        async with worker_session_factory() as session, session.begin():
            # CRITICAL: apply RLS INSIDE the transaction — SET LOCAL does not
            # survive across the asyncio.run() boundary (ADR-0005).
            await apply_session_rls(session, RlsContext(bypass=True))

            svc = CalendarService(session, settings=settings, redis=redis_client)
            new_notification_ids, spawn_candidates = await svc.poll_inbound()

        # POST-COMMIT: fan out any calendar.disconnected notifications only
        # after the disconnect + notification rows are durably committed.
        if new_notification_ids:
            from app.modules.notification.service import enqueue_fanout  # noqa: PLC0415

            enqueue_fanout(new_notification_ids)

        # POST-COMMIT (review-gate FIX 2): a recurring task completed via an
        # inbound Google Calendar deletion still needs its next occurrence
        # spawned — TaskService.complete() (the service-layer call
        # poll_inbound uses) does not itself enqueue the spawn worker, unlike
        # the task API's complete_task route.
        if spawn_candidates:
            from app.workers.tasks.recurring_tasks import (  # noqa: PLC0415
                enqueue_spawn_next_occurrence,
            )

            for spawn_task_id, spawn_ws_id, spawn_org_id in spawn_candidates:
                enqueue_spawn_next_occurrence(spawn_task_id, spawn_ws_id, spawn_org_id)

        return {
            "polled": True,
            "new_notifications": len(new_notification_ids),
            "spawn_enqueued": len(spawn_candidates),
        }
    except Exception as exc:
        logger.exception("calendar.poll_calendar_inbound: error: %s", exc)
        if task is not None:
            raise task.retry(exc=exc) from exc
        raise
    finally:
        await redis_client.aclose()
        reset_rls_context(token)
