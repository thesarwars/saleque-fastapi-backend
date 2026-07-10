"""Tests for the recurring-task spawn worker (EPIC-19 / STORY-073, T4).

All DB-touching tests connect to the real Postgres instance (mirrors
``tests/workers/test_trash_purge.py`` / ``tests/workers/test_reports_rls.py``
/ ``tests/modules/task/test_migration_029_recurrence.py``) — the idempotency
guarantee (D1) hinges on the real partial UNIQUE index
``uq_tasks_recurrence_parent_occurrence``, which cannot be faithfully proven
with a fully-mocked session.

Covers
------
- Completing a recurring task spawns exactly ONE next instance (correct
  due_at, occurrence_idx, parent=root, first non-terminal stage,
  completed_at NULL, spent_seconds 0).
- REPLAY: calling spawn_next_occurrence twice for the same completion
  creates ZERO extra rows (D1 idempotency via the partial UNIQUE index).
- OFF SWITCH: recurrence_enabled=False → no spawn.
- SERIES EXHAUSTION: COUNT exhausted → no spawn.
- COUNT bounding across REPEATED spawns (proves the ROOT's anchor is used
  as dtstart on every call, not the previous instance's — see the module
  docstring in app/workers/tasks/recurring_tasks.py).
- Beat wiring: celery_app.conf.beat_schedule contains the due-sweep entry
  and both tasks are registered.
- The due-sweep enumerates overdue spawn_on='due_at' tasks with no next
  instance yet, and skips ones that already have a next instance.
- P5 perf smoke: a few hundred sequential spawns complete within a sane
  time budget (the epic's 10k/<60s numeric target is DEFERRED to dedicated
  load testing — this is a smoke assertion only).

All ids use ``uuid.uuid7()`` per project convention.
"""

from __future__ import annotations

import contextlib
import datetime
import time
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB connection — same as existing worker/RLS tests
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Fresh NullPool session — no RLS GUCs set, no bypass."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


def _utc(y: int, m: int, d: int, h: int = 9) -> datetime.datetime:
    return datetime.datetime(y, m, d, h, 0, 0, tzinfo=datetime.UTC)


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _insert_user(session: AsyncSession, *, label: str) -> uuid.UUID:
    user_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for a random suffix only
    await session.execute(
        text(
            """
            INSERT INTO users
                (id, email, first_name, last_name, full_name, status, created_at, updated_at)
            VALUES (:id, :email, :first_name, :last_name, :name, 'active', now(), now())
            """
        ),
        {
            "id": str(user_id),
            "email": f"{slug}@recurring-tasks-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_org_ws_user(
    session: AsyncSession, *, label: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = await _insert_user(session, label=label)
    slug = f"{label}-{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            """
            INSERT INTO organizations (id, name, slug, owner_user_id, created_at, updated_at)
            VALUES (:id, :name, :slug, :owner, now(), now())
            """
        ),
        {"id": str(org_id), "name": f"{label} Org", "slug": f"org-{slug}", "owner": str(user_id)},
    )
    await session.execute(
        text(
            """
            INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, now(), now())
            """
        ),
        {"id": str(ws_id), "org_id": str(org_id), "name": f"{label} WS", "slug": f"ws-{slug}"},
    )
    return org_id, ws_id, user_id


async def _insert_pipeline_with_stages(
    session: AsyncSession, *, org_id: uuid.UUID, ws_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Task pipeline with 3 stages: To Do (0, non-terminal), Doing (1,
    non-terminal), Done (2, terminal). Two non-terminal stages so the "FIRST
    non-terminal by position" resolution is actually exercised (not just a
    single-candidate pipeline).

    Returns (pipeline_id, todo_stage_id, doing_stage_id, done_stage_id).
    """
    pipeline_id = uuid.uuid7()
    todo_id = uuid.uuid7()
    doing_id = uuid.uuid7()
    done_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO pipelines (id, organization_id, workspace_id, name, kind,
                                   is_default, created_at, updated_at)
            VALUES (:id, :org, :ws, 'Test Recurring Task Pipeline', 'task', false, now(), now())
            """
        ),
        {"id": str(pipeline_id), "org": str(org_id), "ws": str(ws_id)},
    )
    for stage_id, sname, pos, terminal in (
        (todo_id, "To Do", 0, False),
        (doing_id, "Doing", 1, False),
        (done_id, "Done", 2, True),
    ):
        await session.execute(
            text(
                """
                INSERT INTO pipeline_stages (id, pipeline_id, workspace_id, name,
                                             position, is_default, is_terminal, win,
                                             created_at, updated_at)
                VALUES (:id, :pipeline, :ws, :name, :pos, false, :terminal, false,
                        now(), now())
                """
            ),
            {
                "id": str(stage_id),
                "pipeline": str(pipeline_id),
                "ws": str(ws_id),
                "name": sname,
                "pos": pos,
                "terminal": terminal,
            },
        )
    return pipeline_id, todo_id, doing_id, done_id


async def _insert_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    owner_user_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    stage_id: uuid.UUID,
    name: str,
    due_at: datetime.datetime | None = None,
    completed_at: datetime.datetime | None = None,
    recurring_rule: str | None = None,
    recurrence_parent_id: uuid.UUID | None = None,
    occurrence_idx: int | None = None,
    recurrence_enabled: bool = True,
    recurrence_spawn_on: str = "completed_at",
    priority: str = "Medium",
) -> uuid.UUID:
    task_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO tasks (
                id, organization_id, workspace_id, owner_user_id,
                pipeline_id, stage_id, name, due_at, completed_at,
                spent_seconds, priority, recurring_rule, recurrence_parent_id,
                occurrence_idx, recurrence_enabled, recurrence_spawn_on,
                created_at, updated_at
            )
            VALUES (
                :id, :org, :ws, :owner,
                :pipeline, :stage, :name, :due_at, :completed_at,
                0, :priority, :recurring_rule, :recurrence_parent_id,
                :occurrence_idx, :recurrence_enabled, :recurrence_spawn_on,
                now(), now()
            )
            """
        ),
        {
            "id": str(task_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(owner_user_id),
            "pipeline": str(pipeline_id),
            "stage": str(stage_id),
            "name": name,
            "due_at": due_at,
            "completed_at": completed_at,
            "priority": priority,
            "recurring_rule": recurring_rule,
            "recurrence_parent_id": str(recurrence_parent_id) if recurrence_parent_id else None,
            "occurrence_idx": occurrence_idx,
            "recurrence_enabled": recurrence_enabled,
            "recurrence_spawn_on": recurrence_spawn_on,
        },
    )
    return task_id


async def _fetch_task(session: AsyncSession, task_id: uuid.UUID):
    result = await session.execute(
        text(
            """
            SELECT id, workspace_id, owner_user_id, name, priority, stage_id,
                   due_at, completed_at, spent_seconds, recurring_rule,
                   recurrence_parent_id, occurrence_idx, recurrence_enabled,
                   recurrence_spawn_on
            FROM tasks WHERE id = :id
            """
        ),
        {"id": str(task_id)},
    )
    return result.one()


async def _count_children(
    session: AsyncSession, *, ws_id: uuid.UUID, parent_id: uuid.UUID
) -> int:
    result = await session.execute(
        text(
            "SELECT COUNT(*) FROM tasks WHERE workspace_id = :ws AND recurrence_parent_id = :p"
        ),
        {"ws": str(ws_id), "p": str(parent_id)},
    )
    return int(result.scalar_one())


async def _cleanup(
    session: AsyncSession,
    *,
    ws_ids: list[uuid.UUID],
    pipeline_ids: list[uuid.UUID],
    org_ids: list[uuid.UUID],
    user_ids: list[uuid.UUID],
) -> None:
    for ws_id in ws_ids:
        await session.execute(
            text("DELETE FROM tasks WHERE workspace_id = :ws"), {"ws": str(ws_id)}
        )
    for pipeline_id in pipeline_ids:
        await session.execute(
            text("DELETE FROM pipeline_stages WHERE pipeline_id = :p"), {"p": str(pipeline_id)}
        )
    for pipeline_id in pipeline_ids:
        await session.execute(text("DELETE FROM pipelines WHERE id = :p"), {"p": str(pipeline_id)})
    for ws_id in ws_ids:
        await session.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": str(ws_id)})
    for org_id in org_ids:
        await session.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)})
    for user_id in user_ids:
        await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)})


class _Fixture:
    """One seeded org/workspace/pipeline, torn down via async context manager."""

    def __init__(self) -> None:
        self.org_id: uuid.UUID
        self.ws_id: uuid.UUID
        self.user_id: uuid.UUID
        self.pipeline_id: uuid.UUID
        self.todo_stage_id: uuid.UUID
        self.doing_stage_id: uuid.UUID
        self.done_stage_id: uuid.UUID


@contextlib.asynccontextmanager
async def _seeded_workspace(label: str) -> AsyncGenerator[_Fixture]:
    fx = _Fixture()
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        fx.org_id, fx.ws_id, fx.user_id = await _insert_org_ws_user(session, label=label)
        (
            fx.pipeline_id,
            fx.todo_stage_id,
            fx.doing_stage_id,
            fx.done_stage_id,
        ) = await _insert_pipeline_with_stages(session, org_id=fx.org_id, ws_id=fx.ws_id)
    try:
        yield fx
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                ws_ids=[fx.ws_id],
                pipeline_ids=[fx.pipeline_id],
                org_ids=[fx.org_id],
                user_ids=[fx.user_id],
            )


# ---------------------------------------------------------------------------
# Spawn-on-complete: exactly one next instance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_spawn_creates_exactly_one_next_instance() -> None:
    from app.workers.tasks.recurring_tasks import _spawn_next_occurrence_async

    async with _seeded_workspace("spawn-basic") as fx:
        due = _utc(2026, 8, 3)  # a Monday
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            root_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.done_stage_id,
                name="Weekly standup notes",
                due_at=due,
                completed_at=due,
                recurring_rule="FREQ=WEEKLY;BYDAY=MO",
                recurrence_spawn_on="completed_at",
            )

        result = await _spawn_next_occurrence_async(
            task_id=str(root_id), workspace_id=str(fx.ws_id), organization_id=str(fx.org_id)
        )

        assert result["spawned"] is True, result
        assert result["occurrence_idx"] == 1
        new_task_id = uuid.UUID(result["task_id"])

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row = await _fetch_task(session, new_task_id)

        assert row.recurrence_parent_id == root_id
        assert row.occurrence_idx == 1
        assert row.stage_id == fx.todo_stage_id, "must land in the FIRST non-terminal stage"
        assert row.completed_at is None
        assert row.spent_seconds == 0
        assert row.name == "Weekly standup notes"
        assert row.owner_user_id == fx.user_id
        assert row.due_at == due + datetime.timedelta(days=7)


# ---------------------------------------------------------------------------
# Outbound calendar sync enqueue on spawn (review-gate FIX 1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_spawn_enqueues_outbound_calendar_sync_for_new_task() -> None:
    """A successful spawn must enqueue an outbound Google Calendar sync for
    the NEWLY spawned task id.

    ``spawn_next_occurrence`` inserts the next occurrence via a direct
    ``pg_insert(Task)`` — it never goes through the task API routes, so
    nothing else would ever trigger ``calendar_sync.enqueue_task_sync`` for
    it (review-gate FIX 1: spawned recurring occurrences were previously
    invisible on the assignee's Google Calendar).
    """
    from app.workers.tasks.recurring_tasks import _spawn_next_occurrence_async

    async with _seeded_workspace("spawn-calendar-sync") as fx:
        due = _utc(2026, 8, 3)  # a Monday
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            root_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.done_stage_id,
                name="Weekly standup notes (calendar sync)",
                due_at=due,
                completed_at=due,
                recurring_rule="FREQ=WEEKLY;BYDAY=MO",
                recurrence_spawn_on="completed_at",
            )

        with patch("app.workers.tasks.recurring_tasks.enqueue_task_sync") as mock_enqueue:
            result = await _spawn_next_occurrence_async(
                task_id=str(root_id), workspace_id=str(fx.ws_id), organization_id=str(fx.org_id)
            )

        assert result["spawned"] is True, result
        new_task_id = uuid.UUID(result["task_id"])

        mock_enqueue.assert_called_once_with(new_task_id, fx.ws_id, fx.org_id)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_replay_no_op_does_not_enqueue_calendar_sync() -> None:
    """A replayed spawn (ON CONFLICT DO NOTHING no-op) must NOT enqueue an
    outbound calendar sync — only a genuinely NEW row triggers one, keeping
    the D1 idempotency guarantee intact for the calendar-sync trigger too.
    """
    from app.workers.tasks.recurring_tasks import _spawn_next_occurrence_async

    async with _seeded_workspace("spawn-calendar-sync-replay") as fx:
        due = _utc(2026, 8, 3)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            root_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.done_stage_id,
                name="Idempotent calendar-sync series",
                due_at=due,
                completed_at=due,
                recurring_rule="FREQ=DAILY",
                recurrence_spawn_on="completed_at",
            )

        kwargs = dict(
            task_id=str(root_id), workspace_id=str(fx.ws_id), organization_id=str(fx.org_id)
        )
        with patch("app.workers.tasks.recurring_tasks.enqueue_task_sync") as mock_enqueue:
            first = await _spawn_next_occurrence_async(**kwargs)
            second = await _spawn_next_occurrence_async(**kwargs)

        assert first["spawned"] is True
        assert second["spawned"] is False
        assert second["reason"] == "already_exists"
        # Exactly ONE call total (from `first`'s successful spawn) — `second`
        # (the replay no-op) must NOT have triggered a second enqueue.
        mock_enqueue.assert_called_once()


# ---------------------------------------------------------------------------
# D1 — replay idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_replay_is_idempotent_zero_extra_rows() -> None:
    from app.workers.tasks.recurring_tasks import _spawn_next_occurrence_async

    async with _seeded_workspace("spawn-replay") as fx:
        due = _utc(2026, 8, 3)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            root_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.done_stage_id,
                name="Idempotent series",
                due_at=due,
                completed_at=due,
                recurring_rule="FREQ=DAILY",
                recurrence_spawn_on="completed_at",
            )

        kwargs = dict(
            task_id=str(root_id), workspace_id=str(fx.ws_id), organization_id=str(fx.org_id)
        )
        first = await _spawn_next_occurrence_async(**kwargs)
        second = await _spawn_next_occurrence_async(**kwargs)

        assert first["spawned"] is True
        assert second["spawned"] is False
        assert second["reason"] == "already_exists"
        assert second["occurrence_idx"] == first["occurrence_idx"]

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            count = await _count_children(session, ws_id=fx.ws_id, parent_id=root_id)
        assert count == 1, "replay must create ZERO extra rows"


# ---------------------------------------------------------------------------
# Off switch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_off_switch_prevents_spawn() -> None:
    from app.workers.tasks.recurring_tasks import _spawn_next_occurrence_async

    async with _seeded_workspace("spawn-off") as fx:
        due = _utc(2026, 8, 3)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            root_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.done_stage_id,
                name="Disabled series",
                due_at=due,
                completed_at=due,
                recurring_rule="FREQ=DAILY",
                recurrence_enabled=False,
            )

        result = await _spawn_next_occurrence_async(
            task_id=str(root_id), workspace_id=str(fx.ws_id), organization_id=str(fx.org_id)
        )

        assert result == {"spawned": False, "reason": "recurrence_disabled"}

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            count = await _count_children(session, ws_id=fx.ws_id, parent_id=root_id)
        assert count == 0


# ---------------------------------------------------------------------------
# Series exhaustion (COUNT)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_series_exhaustion_no_spawn() -> None:
    from app.workers.tasks.recurring_tasks import _spawn_next_occurrence_async

    async with _seeded_workspace("spawn-exhausted") as fx:
        due = _utc(2026, 8, 3)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            root_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.done_stage_id,
                name="One-shot series",
                due_at=due,
                completed_at=due,
                recurring_rule="FREQ=DAILY;COUNT=1",
            )

        result = await _spawn_next_occurrence_async(
            task_id=str(root_id), workspace_id=str(fx.ws_id), organization_id=str(fx.org_id)
        )

        assert result == {"spawned": False, "reason": "series_exhausted"}


# ---------------------------------------------------------------------------
# COUNT bounding across REPEATED spawns — proves the root anchor is reused
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_count_bounding_across_repeated_spawns() -> None:
    """FREQ=DAILY;COUNT=3 anchored at the ROOT's due_at yields exactly 2
    further spawns (occurrences 2 and 3) then exhausts on the 3rd attempt.

    If the worker incorrectly re-anchored dtstart to each *previous
    instance's* own due_at (instead of always the series root's), COUNT
    would silently reset on every spawn and the series would never exhaust
    — this test would then fail because the 3rd call would still return
    spawned=True.
    """
    from app.workers.tasks.recurring_tasks import _spawn_next_occurrence_async

    async with _seeded_workspace("spawn-count-bound") as fx:
        due = _utc(2026, 8, 3)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            root_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.done_stage_id,
                name="Three-shot series",
                due_at=due,
                completed_at=due,
                recurring_rule="FREQ=DAILY;COUNT=3",
            )

        kwargs = dict(workspace_id=str(fx.ws_id), organization_id=str(fx.org_id))

        first = await _spawn_next_occurrence_async(task_id=str(root_id), **kwargs)
        assert first["spawned"] is True
        assert first["occurrence_idx"] == 1
        instance1_id = uuid.UUID(first["task_id"])

        second = await _spawn_next_occurrence_async(task_id=str(instance1_id), **kwargs)
        assert second["spawned"] is True
        assert second["occurrence_idx"] == 2
        instance2_id = uuid.UUID(second["task_id"])

        third = await _spawn_next_occurrence_async(task_id=str(instance2_id), **kwargs)
        assert third == {"spawned": False, "reason": "series_exhausted"}, (
            f"COUNT=3 must exhaust after 2 spawns (3 total occurrences including "
            f"the root) — got {third!r}. A spawned=True here means the worker is "
            f"re-anchoring dtstart to the previous instance instead of the series "
            f"root, silently resetting COUNT on every spawn."
        )


# ---------------------------------------------------------------------------
# Beat wiring (P3)
# ---------------------------------------------------------------------------


def test_beat_wiring_registered() -> None:
    """celery_app must actually carry the due-sweep beat entry and both
    recurring_tasks Celery task names must be registered.

    Importing app.workers.tasks.recurring_tasks (a plain Python import, no DB
    needed) triggers app/workers/tasks/__init__.py, which registers all
    sibling task modules with celery_app — mirroring how importing any single
    task submodule elsewhere in the suite (e.g. test_timer_watchdog.py)
    already does.
    """
    import app.workers.tasks.recurring_tasks  # noqa: F401
    from app.workers.celery_app import celery_app

    assert "tasks-recurrence-due-sweep" in celery_app.conf.beat_schedule, (
        "celery_app.conf.beat_schedule is missing the due-sweep entry — "
        "app/workers/celery_app.py must import app/workers/schedules.py so "
        "the beat_schedule assignment actually runs (P3)."
    )
    entry = celery_app.conf.beat_schedule["tasks-recurrence-due-sweep"]
    assert entry["task"] == "tasks.recurrence_due_sweep"

    assert "tasks.spawn_next_occurrence" in celery_app.tasks
    assert "tasks.recurrence_due_sweep" in celery_app.tasks


# ---------------------------------------------------------------------------
# Due-sweep enumeration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_due_sweep_dispatches_overdue_and_skips_already_spawned() -> None:
    from app.workers.tasks.recurring_tasks import _recurrence_due_sweep_async

    async with _seeded_workspace("due-sweep") as fx:
        past = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            # Candidate A: overdue, spawn_on='due_at', no next instance yet.
            task_a = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Overdue due-based series",
                due_at=past,
                recurring_rule="FREQ=DAILY",
                recurrence_spawn_on="due_at",
            )
            # Candidate B: overdue, spawn_on='due_at', but ALREADY has a next
            # instance (occurrence_idx=1) — must be excluded by the NOT EXISTS
            # guard so the sweep does not dispatch it forever.
            task_b = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Overdue but already spawned",
                due_at=past,
                recurring_rule="FREQ=DAILY",
                recurrence_spawn_on="due_at",
            )
            await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.todo_stage_id,
                name="Already-spawned next instance",
                due_at=past + datetime.timedelta(days=1),
                recurring_rule="FREQ=DAILY",
                recurrence_spawn_on="due_at",
                recurrence_parent_id=task_b,
                occurrence_idx=1,
            )

        with patch(
            "app.workers.tasks.recurring_tasks.spawn_next_occurrence.delay"
        ) as mock_delay:
            result = await _recurrence_due_sweep_async()

        dispatched_ids = {call.args[0] for call in mock_delay.call_args_list}
        assert str(task_a) in dispatched_ids
        assert str(task_b) not in dispatched_ids
        assert result["dispatched"] == len(mock_delay.call_args_list)


# ---------------------------------------------------------------------------
# P5 — perf smoke (NOT the epic's 10k/<60s SLA proof; see module docstring)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_spawn_perf_smoke() -> None:
    """A few hundred sequential spawns complete within a generous time budget.

    This is a smoke assertion, not a load test. The epic's numeric perf
    targets (10k spawns < 60s; outbound sync p95 < 1s/task) are DEFERRED to
    dedicated load testing — see the EPIC-19 sign-off (P5).
    """
    from app.workers.tasks.recurring_tasks import _spawn_next_occurrence_async

    n = 200
    time_budget_seconds = 30.0

    async with _seeded_workspace("spawn-perf") as fx:
        due = _utc(2026, 1, 1)
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            current_id = await _insert_task(
                session,
                org_id=fx.org_id,
                ws_id=fx.ws_id,
                owner_user_id=fx.user_id,
                pipeline_id=fx.pipeline_id,
                stage_id=fx.done_stage_id,
                name="Perf-smoke daily series",
                due_at=due,
                completed_at=due,
                recurring_rule="FREQ=DAILY",
            )

        started = time.monotonic()
        for i in range(n):
            result = await _spawn_next_occurrence_async(
                task_id=str(current_id),
                workspace_id=str(fx.ws_id),
                organization_id=str(fx.org_id),
            )
            assert result["spawned"] is True, f"spawn #{i} failed: {result!r}"
            current_id = uuid.UUID(result["task_id"])
        elapsed = time.monotonic() - started

        assert elapsed < time_budget_seconds, (
            f"{n} sequential spawns took {elapsed:.2f}s — expected < "
            f"{time_budget_seconds}s smoke budget. (Not the epic's 10k/<60s "
            f"SLA — that is deferred to dedicated load testing.)"
        )
