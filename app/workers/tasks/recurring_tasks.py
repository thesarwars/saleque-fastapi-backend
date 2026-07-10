"""Celery tasks for recurring-task spawning (EPIC-19 / STORY-073, T4).

Task inventory
--------------
tasks.spawn_next_occurrence  — idempotently spawn the next instance of a
                                recurring series from a single completed/due
                                task.
tasks.recurrence_due_sweep   — periodic beat sweep: finds overdue tasks whose
                                ``recurrence_spawn_on == 'due_at'`` and have no
                                next instance yet, and dispatches
                                ``spawn_next_occurrence`` for each.

Worker RLS pattern (mirrors ``analytics.export_csv`` / ``trash_purge``)
------------------------------------------------------------------------
- Uses ``worker_session_factory`` (NullPool) — NEVER the pooled web session
  factory (a pooled connection bound to a previous, now-closed event loop
  would raise once reused by the next ``asyncio.run`` task).
- ``apply_session_rls(session, RlsContext(...))`` is called INSIDE
  ``session.begin()`` because ``SET LOCAL`` does not survive across the
  ``asyncio.run`` boundary (ADR-0005). ``tasks``/``task_time_entries`` now run
  under FORCE ROW LEVEL SECURITY (migration 029, R2) so this is load-bearing —
  a worker session that never calls ``apply_session_rls`` would see zero rows.
- ``spawn_next_occurrence`` is single-workspace scoped: the caller (the task
  API route, or the due-sweep below) always knows the task's
  ``organization_id``/``workspace_id`` up front, so we apply a real tenant
  RLS context (``bypass=False``) rather than a blanket bypass — this is
  DB-enforced defense in depth, not just a Python-level filter.
- ``recurrence_due_sweep`` enumerates candidates across ALL workspaces first
  (bypass + raw SQL, no ORM model loaded, mirrors ``trash_purge`` phase 1),
  then dispatches one ``spawn_next_occurrence`` sub-task per candidate — each
  sub-task opens its own properly-scoped session.

``dtstart`` anchor design choice (CRITICAL — see app/modules/task/recurrence.py)
---------------------------------------------------------------------------------
``tasks.recurring_rule`` stores only the RRULE clause (no DTSTART). The
*anchor* that fixes the recurrence pattern — and where ``COUNT``/``UNTIL``
bounding starts counting from — must be supplied on every call. This worker
always resolves the SERIES ROOT (``task.recurrence_parent_id or task.id``)
and uses the **root's own ``due_at``** (falling back to the root's
``created_at`` when it has no due date) as ``dtstart`` on every spawn — never
the completing/due instance's own timestamp. Re-anchoring on each spawn would
silently reset a ``COUNT``/``UNTIL``-bounded series and it would never
exhaust; the ``test_count_bounding_across_repeated_spawns`` test in
``tests/workers/test_recurring_tasks.py`` specifically exercises this.

The *cursor* (``after``) is the completing/due task's own ``due_at`` (falling
back to ``completed_at``, then "now") — "give me the first occurrence
strictly after this task's *scheduled* time" — not ``completed_at``, so a
task completed late does not shift the whole series (completing Monday's
task on Tuesday still produces "next Monday", not "next Tuesday").

D1 idempotency
---------------
The INSERT targets the partial UNIQUE index
``uq_tasks_recurrence_parent_occurrence (workspace_id, recurrence_parent_id,
occurrence_idx) WHERE recurrence_parent_id IS NOT NULL`` via
``ON CONFLICT ... DO NOTHING`` (inference-based — this is a bare unique
INDEX, not a named table CONSTRAINT, so ``constraint=`` cannot be used; a
matching ``index_elements``/``index_where`` pair is required instead). A
replayed/concurrent spawn for the same (workspace, parent, occurrence_idx)
therefore returns cleanly with ``spawned=False`` instead of a duplicate row
or a 500.

Spawn-on-complete integration point
-------------------------------------
``enqueue_spawn_next_occurrence`` is called POST-COMMIT from
``app/modules/task/api/internal.py``'s ``complete_task`` route — mirroring
the existing ``enqueue_fanout``/``enqueue_search_index`` precedent — only
when the just-completed task has ``recurring_rule`` set and
``recurrence_spawn_on == 'completed_at'`` (spawn-on-due tasks are picked up
by ``recurrence_due_sweep`` instead). The worker itself re-validates
``recurrence_enabled``/``recurring_rule`` and is idempotent, so a caller that
enqueues a bit too eagerly is still safe.

Outbound calendar sync for spawned occurrences (review-gate FIX 1)
---------------------------------------------------------------------
``spawn_next_occurrence`` inserts the next occurrence via a direct
``pg_insert(Task)`` — it never goes through the task API routes, so none of
the ``enqueue_task_sync(...)`` calls those routes make on create/update/
complete/delete would ever fire for a spawned instance. Without an explicit
trigger here, every spawned recurring task would be durably created in
Postgres but silently invisible on its assignee's Google Calendar. This
worker therefore calls ``calendar_sync.enqueue_task_sync(inserted_id,
workspace_id, organization_id)`` itself — mirroring the task API's own
POST-COMMIT enqueue pattern — but ONLY after a SUCCESSFUL insert
(``inserted_id is not None``) AND only once the ``session.begin()`` block
above has actually committed (never from inside the open transaction: a
rolled-back insert must never enqueue a sync for a task that doesn't
durably exist). The ON-CONFLICT-DO-NOTHING replay/no-op path never reaches
this call. ``enqueue_task_sync`` never raises (best-effort, swallowed) and
the outbound sync worker re-resolves the task fresh and independently
decides create/update/remove/no-op, so this is a cheap unconditional
trigger, not a correctness gate.

P5 — perf note
---------------
``test_bulk_spawn_perf_smoke`` spawns a few hundred instances in a loop and
asserts it completes within a generous time budget. The epic's numeric
targets (10k spawns < 60s) are DEFERRED to dedicated load testing — this is
a smoke assertion only, not a load-test SLA proof.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import uuid

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.rls import RlsContext, apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.modules.pipeline.models import PipelineStage
from app.modules.task import recurrence
from app.modules.task.models import Task
from app.modules.task.repository import TaskRepository
from app.workers.celery_app import celery_app
from app.workers.tasks.calendar_sync import enqueue_task_sync

logger = logging.getLogger(__name__)


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


async def _first_non_terminal_stage(session, pipeline_id: uuid.UUID) -> PipelineStage | None:
    """First (lowest-position) non-terminal, non-deleted stage of a pipeline.

    Mirrors ``TaskService._get_done_stage`` (which resolves the first
    *terminal* stage for ``complete()``) but inverted — spawned instances land
    in the first *non-terminal* stage (fork 7 / EPIC-19 sign-off).
    """
    result = await session.execute(
        select(PipelineStage)
        .where(
            PipelineStage.pipeline_id == pipeline_id,
            PipelineStage.is_terminal.is_(False),
            PipelineStage.deleted_at.is_(None),
        )
        .order_by(PipelineStage.position.asc())
        .limit(1)
    )
    return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# spawn_next_occurrence — idempotent single-task spawn
# ---------------------------------------------------------------------------


@celery_app.task(
    name="tasks.spawn_next_occurrence",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def spawn_next_occurrence(
    self, task_id: str, workspace_id: str, organization_id: str
) -> dict:
    """Idempotently spawn the next occurrence of a recurring task series.

    ``task_id`` is the just-completed (spawn_on='completed_at') or overdue
    (spawn_on='due_at') task that triggered this call. See the module
    docstring for the dtstart-anchor design and D1 idempotency.
    """
    return asyncio.run(
        _spawn_next_occurrence_async(
            task_id=task_id,
            workspace_id=workspace_id,
            organization_id=organization_id,
            task=self,
        )
    )


async def _spawn_next_occurrence_async(
    *,
    task_id: str,
    workspace_id: str,
    organization_id: str,
    task=None,  # noqa: ANN001
) -> dict:
    ws_uuid = uuid.UUID(workspace_id)
    org_uuid = uuid.UUID(organization_id)
    tid = uuid.UUID(task_id)

    # Stashed by the success path below (FIX 1) so the outbound calendar
    # sync can be enqueued AFTER the ``session.begin()`` block below has
    # committed — never from inside the open transaction. Stays ``None`` for
    # every other return path (not found / off-switch / exhausted / replay
    # no-op / etc.), so those never enqueue a sync.
    spawned_task_id: uuid.UUID | None = None
    spawn_result: dict | None = None

    token = set_rls_bypass(True)
    try:
        async with worker_session_factory() as session, session.begin():
            # CRITICAL: apply RLS inside the transaction — SET LOCAL does not
            # survive across the asyncio.run() boundary (ADR-0005). tasks now
            # run under FORCE ROW LEVEL SECURITY (migration 029, R2).
            rls_ctx = RlsContext(
                organization_id=org_uuid,
                workspace_id=ws_uuid,
                user_id=None,
                bypass=False,
            )
            await apply_session_rls(session, rls_ctx)

            repo = TaskRepository(session)

            completing_task = await repo.get(tid, workspace_id=ws_uuid)
            if completing_task is None:
                logger.info(
                    "tasks.spawn_next_occurrence: task=%s not found (ws=%s)",
                    task_id,
                    workspace_id,
                )
                return {"spawned": False, "reason": "not_found"}

            # Off switch (per-instance) — checked on the completing/due task,
            # not necessarily the series root, so toggling recurrence_enabled
            # on ANY instance stops further spawns from that point on.
            if not completing_task.recurrence_enabled:
                logger.debug(
                    "tasks.spawn_next_occurrence: recurrence disabled for task=%s",
                    task_id,
                )
                return {"spawned": False, "reason": "recurrence_disabled"}

            if not completing_task.recurring_rule:
                logger.debug(
                    "tasks.spawn_next_occurrence: task=%s has no recurring_rule", task_id
                )
                return {"spawned": False, "reason": "no_rule"}

            root_id = completing_task.recurrence_parent_id or completing_task.id
            root = (
                completing_task
                if root_id == completing_task.id
                else await repo.get(root_id, workspace_id=ws_uuid)
            )
            if root is None:
                logger.warning(
                    "tasks.spawn_next_occurrence: series root=%s missing/deleted "
                    "for task=%s",
                    root_id,
                    task_id,
                )
                return {"spawned": False, "reason": "root_missing"}

            if not root.recurring_rule:
                logger.warning(
                    "tasks.spawn_next_occurrence: series root=%s has no "
                    "recurring_rule (cleared after this instance was spawned?)",
                    root_id,
                )
                return {"spawned": False, "reason": "root_rule_cleared"}

            # Anchor: the series root's own due_at fixes the recurrence pattern
            # and where COUNT/UNTIL start counting from. MUST be the root's
            # timestamp on every call (see module docstring) — never the
            # completing instance's. Falls back to the root's created_at when
            # it has no due date.
            anchor = root.due_at or root.created_at

            # Cursor: "next occurrence strictly after this task's *scheduled*
            # time" — due_at, not completed_at, so a late completion does not
            # shift the series.
            after = completing_task.due_at or completing_task.completed_at or _utcnow()

            try:
                next_dt = recurrence.next_occurrence(
                    root.recurring_rule, after=after, dtstart=anchor
                )
            except recurrence.RecurrenceError:
                logger.exception(
                    "tasks.spawn_next_occurrence: invalid rrule on root=%s", root_id
                )
                return {"spawned": False, "reason": "invalid_rule"}

            if next_dt is None:
                logger.info(
                    "tasks.spawn_next_occurrence: series root=%s exhausted", root_id
                )
                return {"spawned": False, "reason": "series_exhausted"}

            stage = await _first_non_terminal_stage(session, completing_task.pipeline_id)
            if stage is None:
                logger.warning(
                    "tasks.spawn_next_occurrence: no non-terminal stage in "
                    "pipeline=%s — cannot place spawned instance",
                    completing_task.pipeline_id,
                )
                return {"spawned": False, "reason": "no_non_terminal_stage"}

            # D5 — deterministic: parent's (the completing/due task's) own
            # occurrence_idx + 1. Concurrent identical computation is safely
            # deduped by the partial UNIQUE index below.
            occurrence_idx = (completing_task.occurrence_idx or 0) + 1
            new_id = uuid.uuid7()

            # D1 idempotency: ON CONFLICT DO NOTHING targets the partial
            # UNIQUE index uq_tasks_recurrence_parent_occurrence (a bare
            # index, not a named constraint, so index_elements/index_where —
            # not constraint= — is required for Postgres to infer it).
            insert_stmt = (
                pg_insert(Task)
                .values(
                    id=new_id,
                    organization_id=completing_task.organization_id,
                    workspace_id=completing_task.workspace_id,
                    owner_user_id=completing_task.owner_user_id,
                    assignee_user_id=completing_task.assignee_user_id,
                    parent_kind=completing_task.parent_kind,
                    parent_id=completing_task.parent_id,
                    name=completing_task.name,
                    description=completing_task.description,
                    priority=completing_task.priority,
                    pipeline_id=completing_task.pipeline_id,
                    stage_id=stage.id,
                    due_at=next_dt,
                    estimate_seconds=completing_task.estimate_seconds,
                    spent_seconds=0,
                    completed_at=None,
                    recurring_rule=root.recurring_rule,
                    recurrence_parent_id=root_id,
                    occurrence_idx=occurrence_idx,
                    recurrence_enabled=completing_task.recurrence_enabled,
                    recurrence_spawn_on=completing_task.recurrence_spawn_on,
                )
                .on_conflict_do_nothing(
                    index_elements=["workspace_id", "recurrence_parent_id", "occurrence_idx"],
                    index_where=text("recurrence_parent_id IS NOT NULL"),
                )
                .returning(Task.id)
            )
            result = await session.execute(insert_stmt)
            inserted_id = result.scalar_one_or_none()

            if inserted_id is None:
                logger.info(
                    "tasks.spawn_next_occurrence: replay no-op root=%s "
                    "occurrence_idx=%d (already spawned)",
                    root_id,
                    occurrence_idx,
                )
                return {
                    "spawned": False,
                    "reason": "already_exists",
                    "occurrence_idx": occurrence_idx,
                }

            logger.info(
                "tasks.spawn_next_occurrence: spawned task=%s root=%s "
                "occurrence_idx=%d due_at=%s",
                inserted_id,
                root_id,
                occurrence_idx,
                next_dt.isoformat(),
            )
            # Stashed for the POST-COMMIT calendar-sync enqueue below (FIX
            # 1) — NOT enqueued here, inside the still-open transaction.
            spawned_task_id = inserted_id
            spawn_result = {
                "spawned": True,
                "task_id": str(inserted_id),
                "occurrence_idx": occurrence_idx,
                "due_at": next_dt.isoformat(),
            }

        # POST-COMMIT (FIX 1): the ``async with ... session.begin()`` block
        # above has now committed, so the spawned task durably exists.
        # Enqueue the SAME outbound Google Calendar sync the task API routes
        # trigger on create/update/complete/delete — this direct pg_insert()
        # bypasses those routes entirely, so nothing else would ever sync
        # the new instance onto its assignee's calendar. Only reached on the
        # successful-insert path (every other branch above returns early,
        # leaving ``spawned_task_id`` at its ``None`` default) — the
        # ON-CONFLICT-DO-NOTHING replay/no-op path never enqueues.
        if spawned_task_id is not None:
            enqueue_task_sync(spawned_task_id, ws_uuid, org_uuid)
        assert spawn_result is not None  # noqa: S101 — only reached via the success path above
        return spawn_result
    except Exception as exc:
        logger.exception(
            "tasks.spawn_next_occurrence: error task=%s ws=%s: %s",
            task_id,
            workspace_id,
            exc,
        )
        if task is not None:
            raise task.retry(exc=exc) from exc
        raise
    finally:
        reset_rls_context(token)


def enqueue_spawn_next_occurrence(
    task_id: uuid.UUID | str,
    workspace_id: uuid.UUID | str,
    organization_id: uuid.UUID | str,
) -> None:
    """Enqueue the idempotent spawn-next-occurrence Celery task.

    Module-level so it can be called POST-COMMIT by API handlers (mirrors
    ``notification.service.enqueue_fanout`` / ``search.service.enqueue_search_index``).
    Called from ``app/modules/task/api/internal.py``'s ``complete_task`` route
    only when the just-completed task has ``recurring_rule`` set and
    ``recurrence_spawn_on == 'completed_at'``.
    """
    spawn_next_occurrence.delay(str(task_id), str(workspace_id), str(organization_id))


# ---------------------------------------------------------------------------
# recurrence_due_sweep — periodic beat sweep for spawn_on='due_at' series
# ---------------------------------------------------------------------------


@celery_app.task(
    name="tasks.recurrence_due_sweep",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def recurrence_due_sweep(self) -> dict:
    """Find overdue ``recurrence_spawn_on='due_at'`` tasks with no next
    instance yet, and dispatch ``spawn_next_occurrence`` for each.

    Runs under RLS bypass for the enumeration phase (raw SQL, no ORM model
    loaded, across all workspaces — mirrors ``trash_purge`` phase 1); each
    dispatched sub-task opens its own properly-scoped session.
    """
    return asyncio.run(_recurrence_due_sweep_async(task=self))


async def _recurrence_due_sweep_async(*, task=None) -> dict:  # noqa: ANN001
    now = _utcnow()
    token = set_rls_bypass(True)
    candidates: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID]] = []
    try:
        async with worker_session_factory() as session, session.begin():
            # NOT EXISTS guards against re-dispatching forever: once a next
            # instance has been spawned for a source task, it is excluded
            # from future sweeps even though the source task's own due_at
            # is (by definition) always in the past.
            stmt = text(
                """
                SELECT t.id, t.organization_id, t.workspace_id
                FROM tasks t
                WHERE t.recurring_rule IS NOT NULL
                  AND t.recurrence_enabled = true
                  AND t.recurrence_spawn_on = 'due_at'
                  AND t.due_at IS NOT NULL
                  AND t.due_at < :now
                  AND t.deleted_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM tasks child
                      WHERE child.workspace_id = t.workspace_id
                        AND child.recurrence_parent_id = COALESCE(t.recurrence_parent_id, t.id)
                        AND child.occurrence_idx = COALESCE(t.occurrence_idx, 0) + 1
                  )
                """  # noqa: S608
            )
            result = await session.execute(stmt, {"now": now})
            for row in result.fetchall():
                candidates.append(
                    (uuid.UUID(str(row[0])), uuid.UUID(str(row[1])), uuid.UUID(str(row[2])))
                )
    except Exception as exc:
        logger.exception("tasks.recurrence_due_sweep: enumeration failed: %s", exc)
        if task is not None:
            raise task.retry(exc=exc) from exc
        raise
    finally:
        reset_rls_context(token)

    dispatched = 0
    for cand_task_id, org_id, ws_id in candidates:
        spawn_next_occurrence.delay(str(cand_task_id), str(ws_id), str(org_id))
        dispatched += 1

    logger.info(
        "tasks.recurrence_due_sweep: dispatched=%d candidates", dispatched
    )
    return {"dispatched": dispatched}
