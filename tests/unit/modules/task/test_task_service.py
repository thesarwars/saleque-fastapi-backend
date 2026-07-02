"""Unit tests for the Task module — service + schema layer.

Repos / session are mocked, so no DB connection is needed. The focus is the
timer invariants (STORY-034 DoD) plus CRUD/complete validation.
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.exceptions import AppError
from app.modules.task.schemas import TaskCreateIn, TaskUpdateIn
from app.modules.task.service import TaskService
from pydantic import ValidationError

# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    return session


def _ids(n: int = 1) -> list[uuid.UUID]:
    return [uuid.uuid7() for _ in range(n)]


def _make_task(*, ws_id, owner_id, pipeline_id, stage_id, **over) -> SimpleNamespace:
    now = datetime.datetime.now(datetime.timezone.utc)
    base = dict(
        id=uuid.uuid7(),
        organization_id=uuid.uuid7(),
        workspace_id=ws_id,
        owner_user_id=owner_id,
        assignee_user_id=None,
        parent_kind=None,
        parent_id=None,
        name="Test Task",
        description=None,
        priority="Medium",
        pipeline_id=pipeline_id,
        stage_id=stage_id,
        due_at=None,
        estimate_seconds=None,
        spent_seconds=0,
        completed_at=None,
        recurring_rule=None,
        recurrence_parent_id=None,
        occurrence_idx=None,
        recurrence_enabled=True,
        recurrence_spawn_on="completed_at",
        created_at=now,
        updated_at=now,
        deleted_at=None,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _stage(*, pipeline_id, stage_id=None, is_terminal=False, position=0) -> MagicMock:
    s = MagicMock()
    s.id = stage_id or uuid.uuid7()
    s.pipeline_id = pipeline_id
    s.is_terminal = is_terminal
    s.position = position
    s.deleted_at = None
    return s


def _wire(svc: TaskService) -> None:
    """Replace the service's repos with AsyncMock doubles + tag enrichment no-op."""
    svc._repo = AsyncMock()
    svc._te_repo = AsyncMock()
    svc._tag_repo = AsyncMock()
    svc._tag_repo.get_for_record = AsyncMock(return_value=[])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class TestSchemas:
    def test_create_requires_pipeline_id(self) -> None:
        with pytest.raises(Exception):
            TaskCreateIn(stage_id=uuid.uuid7(), name="T")

    def test_create_requires_stage_id(self) -> None:
        with pytest.raises(Exception):
            TaskCreateIn(pipeline_id=uuid.uuid7(), name="T")

    def test_create_requires_name(self) -> None:
        with pytest.raises(Exception):
            TaskCreateIn(pipeline_id=uuid.uuid7(), stage_id=uuid.uuid7())

    def test_create_defaults(self) -> None:
        p = TaskCreateIn(pipeline_id=uuid.uuid7(), stage_id=uuid.uuid7(), name="T")
        assert p.priority == "Medium"
        assert p.spent_seconds if hasattr(p, "spent_seconds") else True  # not on input
        assert p.assignee_user_id is None

    def test_update_rejects_empty_name(self) -> None:
        with pytest.raises(Exception):
            TaskUpdateIn(name="")


# ---------------------------------------------------------------------------
# create / validation
# ---------------------------------------------------------------------------


class TestCreate:
    @pytest.mark.asyncio
    async def test_create_invalid_priority_422(self, mock_session) -> None:
        svc = TaskService(mock_session)
        _wire(svc)
        with pytest.raises(AppError) as ei:
            await svc.create(
                TaskCreateIn(
                    pipeline_id=uuid.uuid7(), stage_id=uuid.uuid7(), name="T", priority="Urgent"
                ),
                organization_id=uuid.uuid7(),
                workspace_id=uuid.uuid7(),
                owner_user_id=uuid.uuid7(),
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PRIORITY"

    @pytest.mark.asyncio
    async def test_create_invalid_parent_kind_422(self, mock_session) -> None:
        svc = TaskService(mock_session)
        _wire(svc)
        with pytest.raises(AppError) as ei:
            await svc.create(
                TaskCreateIn(
                    pipeline_id=uuid.uuid7(),
                    stage_id=uuid.uuid7(),
                    name="T",
                    parent_kind="company",
                ),
                organization_id=uuid.uuid7(),
                workspace_id=uuid.uuid7(),
                owner_user_id=uuid.uuid7(),
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT_KIND"

    @pytest.mark.asyncio
    async def test_create_happy_path(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        stage = _stage(pipeline_id=pipeline_id, stage_id=stage_id)
        pipeline = MagicMock(id=pipeline_id, stages=[stage], deleted_at=None)
        prepo = MagicMock()
        prepo.get = AsyncMock(return_value=pipeline)
        prepo.get_stage = AsyncMock(return_value=stage)
        svc._pipeline_repo = lambda: prepo
        created = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.create = AsyncMock(return_value=created)

        # create() now returns (task, new_notif_ids) tuple
        out, notif_ids = await svc.create(
            TaskCreateIn(pipeline_id=pipeline_id, stage_id=stage_id, name="T"),
            organization_id=uuid.uuid7(),
            workspace_id=ws_id,
            owner_user_id=owner_id,
        )
        assert out is created
        assert isinstance(notif_ids, list)
        svc._repo.create.assert_awaited_once()


# ---------------------------------------------------------------------------
# complete
# ---------------------------------------------------------------------------


class TestComplete:
    @pytest.mark.asyncio
    async def test_complete_blocked_while_timer_running_409(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        svc._te_repo.get_running_for_task = AsyncMock(return_value=MagicMock())  # running!

        with pytest.raises(AppError) as ei:
            await svc.complete(task.id, workspace_id=ws_id, is_manager=True)
        assert ei.value.status_code == 409
        assert ei.value.code == "E_TIMER_RUNNING"

    @pytest.mark.asyncio
    async def test_complete_happy_moves_to_done(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id, done_id = _ids(5)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        svc._te_repo.get_running_for_task = AsyncMock(return_value=None)
        svc._repo.update = AsyncMock(side_effect=lambda t, **f: SimpleNamespace(**{**t.__dict__, **f}))
        # _get_done_stage uses session.execute; stub it
        done = _stage(pipeline_id=pipeline_id, stage_id=done_id, is_terminal=True)
        res = MagicMock()
        res.scalar_one_or_none = MagicMock(return_value=done)
        mock_session.execute = AsyncMock(return_value=res)

        out = await svc.complete(task.id, workspace_id=ws_id, is_manager=True)
        assert out.stage_id == done_id
        assert out.completed_at is not None

    @pytest.mark.asyncio
    async def test_complete_no_terminal_stage_422(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        svc._te_repo.get_running_for_task = AsyncMock(return_value=None)
        res = MagicMock()
        res.scalar_one_or_none = MagicMock(return_value=None)  # no Done stage
        mock_session.execute = AsyncMock(return_value=res)

        with pytest.raises(AppError) as ei:
            await svc.complete(task.id, workspace_id=ws_id, is_manager=True)
        assert ei.value.status_code == 422
        assert ei.value.code == "E_NO_TERMINAL_STAGE"


# ---------------------------------------------------------------------------
# Timer invariants (the critical part)
# ---------------------------------------------------------------------------


class TestTimer:
    @pytest.mark.asyncio
    async def test_start_with_no_running_creates_entry(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id, user_id = _ids(5)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        svc._te_repo.get_running_for_user = AsyncMock(return_value=[])
        svc._te_repo.create_entry = AsyncMock()

        out = await svc.start_timer(task.id, workspace_id=ws_id, user_id=user_id)
        assert out.auto_stopped == []
        assert out.task_id == task.id
        svc._te_repo.create_entry.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_auto_stops_other_running_timer(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id, user_id, other_task = _ids(6)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        started = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=120)
        running = SimpleNamespace(task_id=other_task, started_at=started, ended_at=None)
        svc._te_repo.get_running_for_user = AsyncMock(return_value=[running])
        svc._te_repo.close_entry = AsyncMock()
        svc._te_repo.bump_spent = AsyncMock()
        svc._te_repo.create_entry = AsyncMock()

        out = await svc.start_timer(task.id, workspace_id=ws_id, user_id=user_id)

        assert len(out.auto_stopped) == 1
        assert out.auto_stopped[0].task_id == other_task
        assert out.auto_stopped[0].seconds >= 119
        # the OTHER task's spent_seconds was bumped, and a new entry opened
        svc._te_repo.close_entry.assert_awaited_once()
        svc._te_repo.bump_spent.assert_awaited_once()
        bump_args = svc._te_repo.bump_spent.await_args
        assert bump_args.args[0] == other_task
        svc._te_repo.create_entry.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stop_with_no_running_409(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id, user_id = _ids(5)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        svc._te_repo.get_running_for_task = AsyncMock(return_value=None)

        with pytest.raises(AppError) as ei:
            await svc.stop_timer(task.id, workspace_id=ws_id, user_id=user_id)
        assert ei.value.status_code == 409
        assert ei.value.code == "E_NO_RUNNING_TIMER"

    @pytest.mark.asyncio
    async def test_stop_computes_seconds_and_bumps_spent(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id, user_id = _ids(5)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(
            ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id,
            spent_seconds=300,
        )
        svc._repo.get = AsyncMock(return_value=task)
        started = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=60)
        entry = SimpleNamespace(task_id=task.id, started_at=started, ended_at=None)
        svc._te_repo.get_running_for_task = AsyncMock(return_value=entry)
        svc._te_repo.close_entry = AsyncMock()
        svc._te_repo.bump_spent = AsyncMock()

        out = await svc.stop_timer(task.id, workspace_id=ws_id, user_id=user_id)
        assert out.seconds >= 59
        svc._te_repo.bump_spent.assert_awaited_once()
        # total_spent_seconds comes off the (refreshed) task
        assert out.total_spent_seconds == 300


# ---------------------------------------------------------------------------
# get — running-timer rehydration (page-refresh fix)
# ---------------------------------------------------------------------------


class TestGetRehydratesRunningTimer:
    @pytest.mark.asyncio
    async def test_get_includes_running_timer_started_at(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id, user_id = _ids(5)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        started = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=14)
        svc._te_repo.get_running_started_at = AsyncMock(return_value=started)

        out = await svc.get(task.id, workspace_id=ws_id, user_id=user_id)

        assert out.running_timer_started_at == started
        svc._te_repo.get_running_started_at.assert_awaited_once_with(task.id, user_id=user_id)

    @pytest.mark.asyncio
    async def test_get_none_when_no_running_timer(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id, user_id = _ids(5)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        svc._te_repo.get_running_started_at = AsyncMock(return_value=None)

        out = await svc.get(task.id, workspace_id=ws_id, user_id=user_id)

        assert out.running_timer_started_at is None

    @pytest.mark.asyncio
    async def test_get_without_user_id_skips_timer_lookup(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        svc._te_repo.get_running_started_at = AsyncMock()

        out = await svc.get(task.id, workspace_id=ws_id)

        # Not enriched on the model double; TaskOut defaults the field to None.
        assert getattr(out, "running_timer_started_at", None) is None
        svc._te_repo.get_running_started_at.assert_not_awaited()


# ---------------------------------------------------------------------------
# me_today
# ---------------------------------------------------------------------------


class TestMeToday:
    @pytest.mark.asyncio
    async def test_me_today_passes_assignee_and_day_window(self, mock_session) -> None:
        ws_id, user_id = _ids(2)
        svc = TaskService(mock_session)
        _wire(svc)
        svc._repo.me_today = AsyncMock(return_value=([], None))

        await svc.me_today(workspace_id=ws_id, user_id=user_id)
        svc._repo.me_today.assert_awaited_once()
        kw = svc._repo.me_today.await_args.kwargs
        assert kw["assignee_user_id"] == user_id
        assert kw["day_end"] - kw["day_start"] == datetime.timedelta(days=1)


# ---------------------------------------------------------------------------
# Gap 2 — parent_id existence validation
# ---------------------------------------------------------------------------


class TestParentExists:
    """Service raises E_INVALID_PARENT (422) when parent_id doesn't exist."""

    @pytest.mark.asyncio
    async def test_create_with_unknown_parent_id_422(self, mock_session) -> None:
        from unittest.mock import patch as _patch

        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        parent_id = uuid.uuid7()
        svc = TaskService(mock_session)
        _wire(svc)

        # Wire the pipeline validation to pass.
        stage = _stage(pipeline_id=pipeline_id, stage_id=stage_id)
        pipeline = MagicMock(id=pipeline_id, stages=[stage], deleted_at=None)
        prepo = MagicMock()
        prepo.get = AsyncMock(return_value=pipeline)
        prepo.get_stage = AsyncMock(return_value=stage)
        svc._pipeline_repo = lambda: prepo

        # Patch LeadRepository so .get() returns None (lead not found in workspace).
        with _patch("app.modules.lead.repository.LeadRepository") as MockLeadRepo:
            MockLeadRepo.return_value.get = AsyncMock(return_value=None)
            with pytest.raises(AppError) as ei:
                await svc.create(
                    TaskCreateIn(
                        pipeline_id=pipeline_id,
                        stage_id=stage_id,
                        name="T",
                        parent_kind="lead",
                        parent_id=parent_id,
                    ),
                    organization_id=uuid.uuid7(),
                    workspace_id=ws_id,
                    owner_user_id=owner_id,
                )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT"

    @pytest.mark.asyncio
    async def test_create_with_only_parent_kind_no_id_does_not_validate(self, mock_session) -> None:
        """parent_kind alone (no parent_id) must NOT trigger the existence check."""
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        stage = _stage(pipeline_id=pipeline_id, stage_id=stage_id)
        pipeline = MagicMock(id=pipeline_id, stages=[stage], deleted_at=None)
        prepo = MagicMock()
        prepo.get = AsyncMock(return_value=pipeline)
        prepo.get_stage = AsyncMock(return_value=stage)
        svc._pipeline_repo = lambda: prepo
        created = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.create = AsyncMock(return_value=created)

        # Should not raise; _validate_parent_exists short-circuits when parent_id is None.
        out, _ = await svc.create(
            TaskCreateIn(
                pipeline_id=pipeline_id,
                stage_id=stage_id,
                name="T",
                parent_kind="deal",
                parent_id=None,
            ),
            organization_id=uuid.uuid7(),
            workspace_id=ws_id,
            owner_user_id=owner_id,
        )
        assert out is created

    @pytest.mark.asyncio
    async def test_update_with_unknown_parent_id_422(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        parent_id = uuid.uuid7()
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)
        # Non-terminal stage so we pass the terminal guard.
        prepo = MagicMock()
        prepo.get_stage = AsyncMock(return_value=_stage(pipeline_id=pipeline_id, stage_id=stage_id, is_terminal=False))
        svc._pipeline_repo = lambda: prepo

        from unittest.mock import patch as _patch
        with _patch("app.modules.deal.repository.DealRepository") as MockDealRepo:
            MockDealRepo.return_value.get = AsyncMock(return_value=None)
            with pytest.raises(AppError) as ei:
                await svc.update(
                    task.id,
                    TaskUpdateIn(parent_kind="deal", parent_id=parent_id),
                    workspace_id=ws_id,
                    is_manager=True,
                )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT"


# ---------------------------------------------------------------------------
# update permission guard
# ---------------------------------------------------------------------------


class TestUpdateGuard:
    @pytest.mark.asyncio
    async def test_non_owner_non_assignee_forbidden(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id, intruder = _ids(5)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id)
        svc._repo.get = AsyncMock(return_value=task)

        with pytest.raises(AppError) as ei:
            await svc.update(
                task.id, TaskUpdateIn(name="X"),
                workspace_id=ws_id, is_manager=False, caller_user_id=intruder,
            )
        assert ei.value.status_code == 403
        assert ei.value.code == "E_PERM_DENIED"

    @pytest.mark.asyncio
    async def test_assignee_may_update(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id, assignee = _ids(5)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(
            ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id,
            assignee_user_id=assignee,
        )
        svc._repo.get = AsyncMock(return_value=task)
        # non-terminal stage lookup
        prepo = MagicMock()
        prepo.get_stage = AsyncMock(return_value=_stage(pipeline_id=pipeline_id, stage_id=stage_id))
        svc._pipeline_repo = lambda: prepo
        svc._repo.update = AsyncMock(return_value=task)

        out, notif_ids = await svc.update(
            task.id, TaskUpdateIn(name="X"),
            workspace_id=ws_id, is_manager=False, caller_user_id=assignee,
        )
        assert out is task
        assert isinstance(notif_ids, list)
        svc._repo.update.assert_awaited_once()


# ---------------------------------------------------------------------------
# EPIC-19 / STORY-073 — recurrence: schema-level constraints
# ---------------------------------------------------------------------------


class TestRecurrenceSchemas:
    def test_create_defaults_recurrence_fields(self) -> None:
        p = TaskCreateIn(pipeline_id=uuid.uuid7(), stage_id=uuid.uuid7(), name="T")
        assert p.recurring_rule is None
        assert p.recurrence_enabled is True
        assert p.recurrence_spawn_on == "completed_at"

    def test_create_rejects_invalid_recurrence_spawn_on(self) -> None:
        with pytest.raises(ValidationError):
            TaskCreateIn(
                pipeline_id=uuid.uuid7(),
                stage_id=uuid.uuid7(),
                name="T",
                recurrence_spawn_on="on_delete",
            )

    def test_update_rejects_invalid_recurrence_spawn_on(self) -> None:
        with pytest.raises(ValidationError):
            TaskUpdateIn(recurrence_spawn_on="whenever")

    def test_update_recurrence_fields_unset_by_default(self) -> None:
        """Fields the caller didn't supply stay unset (PATCH must not clobber them)."""
        p = TaskUpdateIn(name="X")
        dumped = p.model_dump(exclude_unset=True)
        assert "recurring_rule" not in dumped
        assert "recurrence_enabled" not in dumped
        assert "recurrence_spawn_on" not in dumped

    def test_read_schema_does_not_expose_system_managed_fields_as_writable(self) -> None:
        """recurrence_parent_id / occurrence_idx are on TaskCreateIn/TaskUpdateIn
        only if explicitly modeled — they must NOT be settable inputs."""
        assert "recurrence_parent_id" not in TaskCreateIn.model_fields
        assert "occurrence_idx" not in TaskCreateIn.model_fields
        assert "recurrence_parent_id" not in TaskUpdateIn.model_fields
        assert "occurrence_idx" not in TaskUpdateIn.model_fields


# ---------------------------------------------------------------------------
# EPIC-19 / STORY-073 — recurrence: create-time RRULE validation
# ---------------------------------------------------------------------------


class TestRecurrenceCreate:
    @pytest.mark.asyncio
    async def test_create_invalid_rrule_422(self, mock_session) -> None:
        svc = TaskService(mock_session)
        _wire(svc)
        with pytest.raises(AppError) as ei:
            await svc.create(
                TaskCreateIn(
                    pipeline_id=uuid.uuid7(),
                    stage_id=uuid.uuid7(),
                    name="T",
                    recurring_rule="not-a-valid-rrule",
                ),
                organization_id=uuid.uuid7(),
                workspace_id=uuid.uuid7(),
                owner_user_id=uuid.uuid7(),
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_RRULE"

    @pytest.mark.asyncio
    async def test_create_unsupported_freq_422(self, mock_session) -> None:
        svc = TaskService(mock_session)
        _wire(svc)
        with pytest.raises(AppError) as ei:
            await svc.create(
                TaskCreateIn(
                    pipeline_id=uuid.uuid7(),
                    stage_id=uuid.uuid7(),
                    name="T",
                    recurring_rule="FREQ=HOURLY;INTERVAL=1",
                ),
                organization_id=uuid.uuid7(),
                workspace_id=uuid.uuid7(),
                owner_user_id=uuid.uuid7(),
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_RRULE"

    @pytest.mark.asyncio
    async def test_create_valid_rrule_persists_with_recurrence_fields(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        stage = _stage(pipeline_id=pipeline_id, stage_id=stage_id)
        pipeline = MagicMock(id=pipeline_id, stages=[stage], deleted_at=None)
        prepo = MagicMock()
        prepo.get = AsyncMock(return_value=pipeline)
        prepo.get_stage = AsyncMock(return_value=stage)
        svc._pipeline_repo = lambda: prepo
        created = _make_task(
            ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id,
            recurring_rule="FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=5",
            recurrence_enabled=True,
            recurrence_spawn_on="due_at",
        )
        svc._repo.create = AsyncMock(return_value=created)

        out, _ = await svc.create(
            TaskCreateIn(
                pipeline_id=pipeline_id,
                stage_id=stage_id,
                name="T",
                recurring_rule="FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=5",
                recurrence_spawn_on="due_at",
            ),
            organization_id=uuid.uuid7(),
            workspace_id=ws_id,
            owner_user_id=owner_id,
        )
        assert out is created
        svc._repo.create.assert_awaited_once()
        kw = svc._repo.create.await_args.kwargs
        assert kw["recurring_rule"] == "FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=5"
        assert kw["recurrence_enabled"] is True
        assert kw["recurrence_spawn_on"] == "due_at"


# ---------------------------------------------------------------------------
# EPIC-19 / STORY-073 — recurrence: update-time RRULE validation + off switch
# ---------------------------------------------------------------------------


class TestRecurrenceUpdate:
    @pytest.mark.asyncio
    async def test_update_invalid_rrule_422(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(
            ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id
        )
        svc._repo.get = AsyncMock(return_value=task)

        with pytest.raises(AppError) as ei:
            await svc.update(
                task.id,
                TaskUpdateIn(recurring_rule="garbage"),
                workspace_id=ws_id,
                is_manager=True,
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_RRULE"

    @pytest.mark.asyncio
    async def test_update_valid_rrule_persists(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(
            ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id
        )
        svc._repo.get = AsyncMock(return_value=task)
        prepo = MagicMock()
        prepo.get_stage = AsyncMock(return_value=_stage(pipeline_id=pipeline_id, stage_id=stage_id))
        svc._pipeline_repo = lambda: prepo
        svc._repo.update = AsyncMock(
            side_effect=lambda t, **f: SimpleNamespace(**{**t.__dict__, **f})
        )

        out, _ = await svc.update(
            task.id,
            TaskUpdateIn(recurring_rule="FREQ=DAILY;COUNT=3"),
            workspace_id=ws_id,
            is_manager=True,
        )
        assert out.recurring_rule == "FREQ=DAILY;COUNT=3"
        svc._repo.update.assert_awaited_once()
        kw = svc._repo.update.await_args.kwargs
        assert kw["recurring_rule"] == "FREQ=DAILY;COUNT=3"

    @pytest.mark.asyncio
    async def test_update_clearing_rrule_does_not_validate(self, mock_session) -> None:
        """PATCH {"recurring_rule": null} clears the series without validation error."""
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(
            ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id,
            recurring_rule="FREQ=DAILY",
        )
        svc._repo.get = AsyncMock(return_value=task)
        prepo = MagicMock()
        prepo.get_stage = AsyncMock(return_value=_stage(pipeline_id=pipeline_id, stage_id=stage_id))
        svc._pipeline_repo = lambda: prepo
        svc._repo.update = AsyncMock(
            side_effect=lambda t, **f: SimpleNamespace(**{**t.__dict__, **f})
        )

        out, _ = await svc.update(
            task.id,
            TaskUpdateIn(recurring_rule=None),
            workspace_id=ws_id,
            is_manager=True,
        )
        assert out.recurring_rule is None

    @pytest.mark.asyncio
    async def test_update_off_switch_persists(self, mock_session) -> None:
        """PATCH {"recurrence_enabled": false} persists — the off switch (D-o-D)."""
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(
            ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id,
            recurring_rule="FREQ=DAILY", recurrence_enabled=True,
        )
        svc._repo.get = AsyncMock(return_value=task)
        prepo = MagicMock()
        prepo.get_stage = AsyncMock(return_value=_stage(pipeline_id=pipeline_id, stage_id=stage_id))
        svc._pipeline_repo = lambda: prepo
        svc._repo.update = AsyncMock(
            side_effect=lambda t, **f: SimpleNamespace(**{**t.__dict__, **f})
        )

        out, _ = await svc.update(
            task.id,
            TaskUpdateIn(recurrence_enabled=False),
            workspace_id=ws_id,
            is_manager=True,
        )
        assert out.recurrence_enabled is False
        svc._repo.update.assert_awaited_once()
        kw = svc._repo.update.await_args.kwargs
        assert kw["recurrence_enabled"] is False
        # Flipping the off switch alone must not touch/require recurring_rule.
        assert "recurring_rule" not in kw

    @pytest.mark.asyncio
    async def test_update_recurrence_spawn_on_persists(self, mock_session) -> None:
        ws_id, owner_id, pipeline_id, stage_id = _ids(4)
        svc = TaskService(mock_session)
        _wire(svc)
        task = _make_task(
            ws_id=ws_id, owner_id=owner_id, pipeline_id=pipeline_id, stage_id=stage_id
        )
        svc._repo.get = AsyncMock(return_value=task)
        prepo = MagicMock()
        prepo.get_stage = AsyncMock(return_value=_stage(pipeline_id=pipeline_id, stage_id=stage_id))
        svc._pipeline_repo = lambda: prepo
        svc._repo.update = AsyncMock(
            side_effect=lambda t, **f: SimpleNamespace(**{**t.__dict__, **f})
        )

        out, _ = await svc.update(
            task.id,
            TaskUpdateIn(recurrence_spawn_on="due_at"),
            workspace_id=ws_id,
            is_manager=True,
        )
        assert out.recurrence_spawn_on == "due_at"
        kw = svc._repo.update.await_args.kwargs
        assert kw["recurrence_spawn_on"] == "due_at"
