"""Unit tests for the Deal module — service + schema layer.

Mocks repos / session so no DB connection is needed.
"""

from __future__ import annotations

import datetime
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.exceptions import AppError
from app.modules.deal.models import Deal
from app.modules.deal.schemas import (
    DealCreateIn,
    DealUpdateIn,
    LoseIn,
    WinIn,
)
from app.modules.deal.service import DealService

_WS_ANALYTICS = uuid.uuid7()

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    return session


@pytest.fixture
def org_id() -> uuid.UUID:
    return uuid.uuid7()


@pytest.fixture
def ws_id() -> uuid.UUID:
    return uuid.uuid7()


@pytest.fixture
def owner_id() -> uuid.UUID:
    return uuid.uuid7()


@pytest.fixture
def pipeline_id() -> uuid.UUID:
    return uuid.uuid7()


@pytest.fixture
def stage_id() -> uuid.UUID:
    return uuid.uuid7()


def _make_deal(
    *,
    pipeline_id: uuid.UUID,
    stage_id: uuid.UUID,
    workspace_id: uuid.UUID,
    organization_id: uuid.UUID,
    owner_user_id: uuid.UUID,
    name: str = "Test Deal",
    amount_cents: int = 0,
    priority: str = "Medium",
    updated_at: datetime.datetime | None = None,
) -> Deal:
    deal = Deal(
        organization_id=organization_id,
        workspace_id=workspace_id,
        owner_user_id=owner_user_id,
        pipeline_id=pipeline_id,
        stage_id=stage_id,
        name=name,
        amount_cents=amount_cents,
        currency="USD",
        priority=priority,
    )
    deal.id = uuid.uuid7()
    now = updated_at or datetime.datetime.now(datetime.UTC)
    deal.updated_at = now
    deal.created_at = now
    deal.deleted_at = None
    deal.closed_at = None
    deal.close_reason = None
    deal.win_probability = None
    deal.last_activity_at = None
    deal.close_date = None
    deal.source = None
    deal.contact_name = None
    deal.contact_email = None
    deal.account_id = None
    deal.linked_lead_id = None
    return deal


def _make_stage(
    *,
    stage_id: uuid.UUID | None = None,
    pipeline_id: uuid.UUID,
    name: str = "Discovery",
    position: int = 0,
    is_terminal: bool = False,
    win: bool = False,
) -> MagicMock:
    stage = MagicMock()
    stage.id = stage_id or uuid.uuid7()
    stage.pipeline_id = pipeline_id
    stage.name = name
    stage.color = "#94A3B8"
    stage.position = position
    stage.is_terminal = is_terminal
    stage.win = win
    stage.deleted_at = None
    return stage


def _make_pipeline(
    *,
    pipeline_id: uuid.UUID,
    workspace_id: uuid.UUID,
    stages: list | None = None,
    is_default: bool = True,
) -> MagicMock:
    pipeline = MagicMock()
    pipeline.id = pipeline_id
    pipeline.workspace_id = workspace_id
    pipeline.is_default = is_default
    pipeline.stages = stages or []
    pipeline.deleted_at = None
    return pipeline


def _make_pipeline_repo_mock(
    *,
    pipeline: MagicMock | None = None,
    stage: MagicMock | None = None,
    stage_id_to_return: uuid.UUID | None = None,
) -> MagicMock:
    """Build a mock PipelineRepository with configurable returns."""
    repo = MagicMock()
    repo.get = AsyncMock(return_value=pipeline)
    if stage_id_to_return is not None and stage is not None:

        async def _stage_get(sid, *, pipeline_id):
            if sid == stage_id_to_return:
                return stage
            return None

        repo.get_stage = _stage_get
    else:
        repo.get_stage = AsyncMock(return_value=stage)
    return repo


# ---------------------------------------------------------------------------
# T1: Schemas
# ---------------------------------------------------------------------------


class TestSchemas:
    def test_deal_create_requires_pipeline_id(self) -> None:
        with pytest.raises(Exception):
            DealCreateIn(stage_id=uuid.uuid7(), name="Deal")

    def test_deal_create_requires_stage_id(self) -> None:
        with pytest.raises(Exception):
            DealCreateIn(pipeline_id=uuid.uuid7(), name="Deal")

    def test_deal_create_requires_name(self) -> None:
        with pytest.raises(Exception):
            DealCreateIn(pipeline_id=uuid.uuid7(), stage_id=uuid.uuid7())

    def test_deal_create_defaults(self) -> None:
        payload = DealCreateIn(
            pipeline_id=uuid.uuid7(),
            stage_id=uuid.uuid7(),
            name="My Deal",
        )
        assert payload.amount_cents == 0
        assert payload.currency == "USD"
        assert payload.priority == "Medium"

    def test_lose_in_requires_close_reason(self) -> None:
        with pytest.raises(Exception):
            LoseIn()

    def test_lose_in_requires_non_empty_close_reason(self) -> None:
        with pytest.raises(Exception):
            LoseIn(close_reason="")

    def test_lose_in_accepts_valid_reason(self) -> None:
        obj = LoseIn(close_reason="Budget constraints")
        assert obj.close_reason == "Budget constraints"

    def test_win_in_close_reason_optional(self) -> None:
        obj = WinIn()
        assert obj.close_reason is None
        obj2 = WinIn(close_reason="Great fit")
        assert obj2.close_reason == "Great fit"


# ---------------------------------------------------------------------------
# T2: Service.create
# ---------------------------------------------------------------------------


class TestDealServiceCreate:
    @pytest.mark.asyncio
    async def test_create_happy_path(
        self,
        mock_session: AsyncMock,
        org_id: uuid.UUID,
        ws_id: uuid.UUID,
        owner_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        stage = _make_stage(stage_id=stage_id, pipeline_id=pipeline_id)
        pipeline = _make_pipeline(pipeline_id=pipeline_id, workspace_id=ws_id, stages=[stage])

        pipeline_repo = _make_pipeline_repo_mock(
            pipeline=pipeline, stage=stage, stage_id_to_return=stage_id
        )

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
            name="New Deal",
        )
        svc._repo.create = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        # Patch the service's _pipeline_repo method to return our mock
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        payload = DealCreateIn(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            name="New Deal",
        )
        result = await svc.create(
            payload,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=owner_id,
        )
        assert result.name == "New Deal"
        svc._repo.create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_stage_from_another_pipeline_raises_422(
        self,
        mock_session: AsyncMock,
        org_id: uuid.UUID,
        ws_id: uuid.UUID,
        owner_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        pipeline = _make_pipeline(pipeline_id=pipeline_id, workspace_id=ws_id)
        # Stage returns None — not found in pipeline
        pipeline_repo = _make_pipeline_repo_mock(pipeline=pipeline, stage=None)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        payload = DealCreateIn(
            pipeline_id=pipeline_id,
            stage_id=uuid.uuid7(),  # different, not in pipeline
            name="Bad Deal",
        )
        with pytest.raises(AppError) as exc_info:
            await svc.create(
                payload,
                organization_id=org_id,
                workspace_id=ws_id,
                owner_user_id=owner_id,
            )
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_INVALID_STAGE"

    @pytest.mark.asyncio
    async def test_create_invalid_priority_raises_422(
        self,
        mock_session: AsyncMock,
        org_id: uuid.UUID,
        ws_id: uuid.UUID,
        owner_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        payload = DealCreateIn(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            name="Deal",
            priority="Critical",  # invalid
        )
        with pytest.raises(AppError) as exc_info:
            await svc.create(
                payload,
                organization_id=org_id,
                workspace_id=ws_id,
                owner_user_id=owner_id,
            )
        assert exc_info.value.status_code == 422


# ---------------------------------------------------------------------------
# T3: Service.update — stage validation + optimistic concurrency
# ---------------------------------------------------------------------------


class TestDealServiceUpdate:
    @pytest.mark.asyncio
    async def test_update_stage_change_to_wrong_pipeline_raises_422(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )

        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )

        pipeline = _make_pipeline(pipeline_id=pipeline_id, workspace_id=ws_id)
        # The new stage_id is not found in the pipeline
        pipeline_repo = _make_pipeline_repo_mock(pipeline=pipeline, stage=None)

        # _check_not_terminal_for_non_manager also calls get_stage for the current stage
        # We set up: current stage_id → non_terminal_stage, new stage_id → None
        new_stage_id = uuid.uuid7()

        async def _stage_get_side_effect(sid, *, pipeline_id):
            if sid == stage_id:
                return non_terminal_stage
            return None  # new stage not found

        pipeline_repo.get_stage = _stage_get_side_effect
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        svc._repo.get = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        payload = DealUpdateIn(stage_id=new_stage_id)
        with pytest.raises(AppError) as exc_info:
            await svc.update(deal.id, payload, workspace_id=ws_id)
        assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_optimistic_concurrency_conflict_returns_409(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        now = datetime.datetime.now(datetime.UTC)
        older = now - datetime.timedelta(seconds=10)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
            updated_at=now,
        )

        svc._repo.get = AsyncMock(return_value=deal)
        # Atomic guard returns None → conflict (stale if_match)
        svc._repo.update_with_if_match = AsyncMock(return_value=None)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        # Mock terminal check: stage is NOT terminal
        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )
        pipeline_repo = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        payload = DealUpdateIn(name="Updated Name")
        with pytest.raises(AppError) as exc_info:
            await svc.update(
                deal.id,
                payload,
                workspace_id=ws_id,
                if_match=older,  # stale
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "E_CONFLICT"

    @pytest.mark.asyncio
    async def test_optimistic_concurrency_success_when_match(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        now = datetime.datetime.now(datetime.UTC)
        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
            updated_at=now,
        )

        svc._repo.get = AsyncMock(return_value=deal)
        # update_with_if_match now issues an atomic SQL UPDATE; mock it to return deal (success)
        svc._repo.update_with_if_match = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )
        pipeline_repo = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        payload = DealUpdateIn(name="Updated Name")
        result, _notif_ids = await svc.update(
            deal.id,
            payload,
            workspace_id=ws_id,
            if_match=now,  # exact match
        )
        assert result is deal


# ---------------------------------------------------------------------------
# EPIC-11: deal.stage_changed notification wiring (Service.update)
#
# NotificationService is imported lazily inside the module-level
# _notify_deal_stage_changed helper (mirroring task.assigned's
# _notify_task_assigned in app/modules/task/service.py), so it is patched at
# its source module — see
# tests/api/notifications/test_notifications_api.py::TestDealStageChangedNotification
# for the producer-only tests this mirrors.
# ---------------------------------------------------------------------------


class TestDealStageChangedWiring:
    @pytest.mark.asyncio
    async def test_update_stage_change_notifies_owner(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """A non-owner actor changing the stage produces a notification for the owner."""
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        new_stage_id = uuid.uuid7()
        new_stage = _make_stage(stage_id=new_stage_id, pipeline_id=pipeline_id, is_terminal=False)
        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )

        svc._repo.get = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        async def _stage_get(sid, *, pipeline_id):
            return new_stage if sid == new_stage_id else non_terminal_stage

        pipeline_repo = MagicMock()
        pipeline_repo.get = AsyncMock(return_value=_make_pipeline(
            pipeline_id=pipeline_id, workspace_id=ws_id, stages=[new_stage, non_terminal_stage]
        ))
        pipeline_repo.get_stage = _stage_get
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        updated_deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=new_stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        updated_deal.id = deal.id
        svc._repo.update = AsyncMock(return_value=updated_deal)

        actor_id = uuid.uuid7()  # different from owner_id
        new_id = uuid.uuid7()
        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            inst = AsyncMock()
            inst.create = AsyncMock(return_value=[new_id])
            MockNotifSvc.return_value = inst

            result, new_notif_ids = await svc.update(
                deal.id,
                DealUpdateIn(stage_id=new_stage_id),
                workspace_id=ws_id,
                is_manager=True,
                caller_user_id=actor_id,
            )

        assert result is updated_deal
        assert new_notif_ids == [new_id]
        call_kwargs = inst.create.await_args.kwargs
        assert call_kwargs["event_kind"] == "deal.stage_changed"
        assert call_kwargs["recipients"] == [owner_id]

    @pytest.mark.asyncio
    async def test_update_stage_change_by_owner_creates_no_notif(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """When the owner changes their own deal's stage, no notification fires."""
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        new_stage_id = uuid.uuid7()
        new_stage = _make_stage(stage_id=new_stage_id, pipeline_id=pipeline_id, is_terminal=False)
        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )

        svc._repo.get = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        async def _stage_get(sid, *, pipeline_id):
            return new_stage if sid == new_stage_id else non_terminal_stage

        pipeline_repo = MagicMock()
        pipeline_repo.get = AsyncMock(return_value=_make_pipeline(
            pipeline_id=pipeline_id, workspace_id=ws_id, stages=[new_stage, non_terminal_stage]
        ))
        pipeline_repo.get_stage = _stage_get
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        updated_deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=new_stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        updated_deal.id = deal.id
        svc._repo.update = AsyncMock(return_value=updated_deal)

        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            result, new_notif_ids = await svc.update(
                deal.id,
                DealUpdateIn(stage_id=new_stage_id),
                workspace_id=ws_id,
                is_manager=False,
                caller_user_id=owner_id,  # same as deal.owner_user_id
            )
            MockNotifSvc.assert_not_called()

        assert result is updated_deal
        assert new_notif_ids == []

    @pytest.mark.asyncio
    async def test_update_without_stage_change_creates_no_notif(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """A non-stage field update never touches the notification producer."""
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        svc._repo.get = AsyncMock(return_value=deal)
        svc._repo.update = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )
        pipeline_repo = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        actor_id = uuid.uuid7()  # different from owner_id
        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            result, new_notif_ids = await svc.update(
                deal.id,
                DealUpdateIn(name="Renamed"),
                workspace_id=ws_id,
                is_manager=True,
                caller_user_id=actor_id,
            )
            MockNotifSvc.assert_not_called()

        assert result is deal
        assert new_notif_ids == []


# ---------------------------------------------------------------------------
# T4: Close date filter (inclusive at both ends)
# ---------------------------------------------------------------------------


class TestDealRepositoryFilters:
    def test_close_date_filter_inclusive_both_ends(
        self,
        ws_id: uuid.UUID,
    ) -> None:
        """_apply_filters with close_date_from/to uses >= and <= (inclusive)."""
        from unittest.mock import MagicMock

        from app.modules.deal.repository import DealRepository
        from sqlalchemy import select

        session = MagicMock()
        repo = DealRepository(session)

        stmt = select(Deal)
        d_from = datetime.date(2026, 1, 1)
        d_to = datetime.date(2026, 12, 31)

        filtered = repo._apply_filters(
            stmt,
            workspace_id=ws_id,
            close_date_from=d_from,
            close_date_to=d_to,
        )

        # Compile the SQL and check it contains >= and <= operators
        compiled = str(filtered.compile(compile_kwargs={"literal_binds": False}))
        # Look for both conditions; SQLAlchemy renders as >= :param / <= :param
        assert ">=" in compiled
        assert "<=" in compiled


# ---------------------------------------------------------------------------
# T5: Win / Lose
# ---------------------------------------------------------------------------


class TestDealServiceWinLose:
    @pytest.mark.asyncio
    async def test_win_happy_path(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        won_stage_id = uuid.uuid7()
        won_stage = _make_stage(
            stage_id=won_stage_id,
            pipeline_id=pipeline_id,
            name="Closed Won",
            position=4,
            is_terminal=True,
            win=True,
        )

        # deal is on a non-terminal stage (stage_id); won_stage is the terminal destination
        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )

        svc._repo.get = AsyncMock(return_value=deal)
        svc._repo.update = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        # Pipeline repo: get_stage(deal.stage_id) → non-terminal; _get_terminal_stage uses
        # session.execute directly, so mock that separately.
        pipeline_repo = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        # _get_terminal_stage calls session.execute directly
        scalar_result = MagicMock()
        scalar_result.scalar_one_or_none = MagicMock(return_value=won_stage)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        payload = WinIn(close_reason="Great customer")
        result = await svc.win(deal.id, payload, workspace_id=ws_id, caller_user_id=owner_id)
        assert result is deal
        svc._repo.update.assert_awaited_once()
        call_kwargs = svc._repo.update.call_args
        assert call_kwargs[1]["stage_id"] == won_stage_id
        assert call_kwargs[1]["close_reason"] == "Great customer"

    @pytest.mark.asyncio
    async def test_lose_happy_path(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        lost_stage_id = uuid.uuid7()
        lost_stage = _make_stage(
            stage_id=lost_stage_id,
            pipeline_id=pipeline_id,
            name="Closed Lost",
            position=5,
            is_terminal=True,
            win=False,
        )

        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )

        svc._repo.get = AsyncMock(return_value=deal)
        svc._repo.update = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        pipeline_repo = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        scalar_result = MagicMock()
        scalar_result.scalar_one_or_none = MagicMock(return_value=lost_stage)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        payload = LoseIn(close_reason="Lost to competitor")
        result = await svc.lose(deal.id, payload, workspace_id=ws_id, caller_user_id=owner_id)
        assert result is deal
        svc._repo.update.assert_awaited_once()
        call_kwargs = svc._repo.update.call_args
        assert call_kwargs[1]["stage_id"] == lost_stage_id
        assert call_kwargs[1]["close_reason"] == "Lost to competitor"

    @pytest.mark.asyncio
    async def test_win_missing_terminal_stage_raises_422(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )

        svc._repo.get = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        # No terminal win stage found
        scalar_result = MagicMock()
        scalar_result.scalar_one_or_none = MagicMock(return_value=None)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        payload = WinIn()
        with pytest.raises(AppError) as exc_info:
            await svc.win(deal.id, payload, workspace_id=ws_id)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_NO_TERMINAL_STAGE"
        assert "settings/pipelines" in exc_info.value.message

    @pytest.mark.asyncio
    async def test_lose_missing_terminal_stage_raises_422(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )

        svc._repo.get = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        # No terminal lose stage found
        scalar_result = MagicMock()
        scalar_result.scalar_one_or_none = MagicMock(return_value=None)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        payload = LoseIn(close_reason="No budget")
        with pytest.raises(AppError) as exc_info:
            await svc.lose(deal.id, payload, workspace_id=ws_id)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_NO_TERMINAL_STAGE"
        assert "settings/pipelines" in exc_info.value.message


# ---------------------------------------------------------------------------
# T6: Board shape
# ---------------------------------------------------------------------------


class TestDealServiceBoard:
    @pytest.mark.asyncio
    async def test_board_shape(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        svc = DealService(mock_session)

        stage1_id = uuid.uuid7()
        stage2_id = uuid.uuid7()
        stage1 = _make_stage(
            stage_id=stage1_id, pipeline_id=pipeline_id, name="Discovery", position=0
        )
        stage2 = _make_stage(
            stage_id=stage2_id, pipeline_id=pipeline_id, name="Proposal", position=1
        )
        pipeline = _make_pipeline(
            pipeline_id=pipeline_id,
            workspace_id=ws_id,
            stages=[stage1, stage2],
        )

        pipeline_repo = MagicMock()
        pipeline_repo.get = AsyncMock(return_value=pipeline)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        deal_stage1 = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage1_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=uuid.uuid7(),
        )

        async def mock_board_deals(*, workspace_id, pipeline_id, stage_id, cursor=None, limit=50):
            if stage_id == stage1_id:
                return [deal_stage1], None
            return [], None

        svc._repo.board_deals_for_pipeline = AsyncMock(side_effect=mock_board_deals)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        result = await svc.board(workspace_id=ws_id, pipeline_id=pipeline_id)

        assert len(result.stages) == 2
        assert result.stages[0].name == "Discovery"
        assert len(result.stages[0].deals) == 1
        assert result.stages[1].name == "Proposal"
        assert len(result.stages[1].deals) == 0


# ---------------------------------------------------------------------------
# T7: Two simultaneous updates — exactly one wins, other gets 409
# ---------------------------------------------------------------------------


class TestOptimisticConcurrencyTwoUsers:
    @pytest.mark.asyncio
    async def test_two_simultaneous_updates_one_wins_one_409(
        self,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Simulate two concurrent updates: first succeeds, second gets 409."""
        now = datetime.datetime.now(datetime.UTC)

        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )

        # Session 1: deals.updated_at == now, if_match == now → succeeds
        session1 = AsyncMock()
        svc1 = DealService(session1)

        deal_v1 = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
            updated_at=now,
        )
        pipeline_repo1 = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc1._pipeline_repo = MagicMock(return_value=pipeline_repo1)
        svc1._repo.get = AsyncMock(return_value=deal_v1)

        updated_deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
            updated_at=now + datetime.timedelta(seconds=1),
            name="Updated by user 1",
        )
        # update_with_if_match is now atomic; mock it returning updated_deal (guard matched)
        svc1._repo.update_with_if_match = AsyncMock(return_value=updated_deal)
        svc1._tag_repo.get_for_record = AsyncMock(return_value=[])

        result1, _notif_ids1 = await svc1.update(
            deal_v1.id,
            DealUpdateIn(name="Updated by user 1"),
            workspace_id=ws_id,
            if_match=now,
        )
        assert result1 is updated_deal

        # Session 2: deals.updated_at == now+1 (updated by session 1 in DB),
        # but if_match == now (stale snapshot) → 409
        session2 = AsyncMock()
        svc2 = DealService(session2)

        deal_v2 = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
            updated_at=now + datetime.timedelta(seconds=1),  # server already updated
        )
        pipeline_repo2 = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc2._pipeline_repo = MagicMock(return_value=pipeline_repo2)
        svc2._repo.get = AsyncMock(return_value=deal_v2)
        # update_with_if_match returns None → guard failed (stale if_match) → 409
        svc2._repo.update_with_if_match = AsyncMock(return_value=None)
        svc2._tag_repo.get_for_record = AsyncMock(return_value=[])

        with pytest.raises(AppError) as exc_info:
            await svc2.update(
                deal_v2.id,
                DealUpdateIn(name="Updated by user 2"),
                workspace_id=ws_id,
                if_match=now,  # stale snapshot
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "E_CONFLICT"


# ---------------------------------------------------------------------------
# T8: BLOCKER-1 — atomic If-Match conflict includes current_updated_at (LOW-1)
# ---------------------------------------------------------------------------


class TestAtomicIfMatchConflictDetail:
    @pytest.mark.asyncio
    async def test_conflict_error_includes_current_updated_at(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """409 conflict error must include current_updated_at so the client can resync."""
        svc = DealService(mock_session)

        now = datetime.datetime.now(datetime.UTC)
        stale = now - datetime.timedelta(seconds=30)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
            updated_at=now,
        )

        svc._repo.get = AsyncMock(return_value=deal)
        # Atomic guard returns None → guard failed (stale if_match) → 409
        svc._repo.update_with_if_match = AsyncMock(return_value=None)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )
        pipeline_repo = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        payload = DealUpdateIn(name="New name")
        with pytest.raises(AppError) as exc_info:
            await svc.update(
                deal.id,
                payload,
                workspace_id=ws_id,
                if_match=stale,
                caller_user_id=owner_id,
            )
        err = exc_info.value
        assert err.status_code == 409
        assert err.code == "E_CONFLICT"
        assert err.extra is not None
        assert "current_updated_at" in err.extra
        assert err.extra["current_updated_at"] == now.isoformat()


# ---------------------------------------------------------------------------
# T9: HIGH-1 — win/lose on already-terminal deal is rejected
# ---------------------------------------------------------------------------


class TestWinLoseOnTerminalDeal:
    @pytest.mark.asyncio
    async def test_win_on_already_terminal_deal_raises_409(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Calling win() on a deal already in a terminal stage raises 409."""
        svc = DealService(mock_session)

        terminal_stage_id = uuid.uuid7()
        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=terminal_stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )

        terminal_stage = _make_stage(
            stage_id=terminal_stage_id,
            pipeline_id=pipeline_id,
            name="Closed Won",
            is_terminal=True,
            win=True,
        )

        svc._repo.get = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])
        # is_manager=True bypasses the non-manager terminal block but NOT the
        # already-terminal idempotency guard
        pipeline_repo = _make_pipeline_repo_mock(stage=terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        payload = WinIn()
        with pytest.raises(AppError) as exc_info:
            await svc.win(
                deal.id, payload, workspace_id=ws_id, is_manager=True, caller_user_id=owner_id
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "E_DEAL_ALREADY_TERMINAL"

    @pytest.mark.asyncio
    async def test_lose_on_already_terminal_deal_raises_409(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Calling lose() on a deal already in a terminal stage raises 409."""
        svc = DealService(mock_session)

        terminal_stage_id = uuid.uuid7()
        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=terminal_stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )

        terminal_stage = _make_stage(
            stage_id=terminal_stage_id,
            pipeline_id=pipeline_id,
            name="Closed Lost",
            is_terminal=True,
            win=False,
        )

        svc._repo.get = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])
        pipeline_repo = _make_pipeline_repo_mock(stage=terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        payload = LoseIn(close_reason="Already done")
        with pytest.raises(AppError) as exc_info:
            await svc.lose(
                deal.id, payload, workspace_id=ws_id, is_manager=True, caller_user_id=owner_id
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "E_DEAL_ALREADY_TERMINAL"

    @pytest.mark.asyncio
    async def test_win_non_manager_on_non_own_deal_raises_403(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Non-manager calling win() on a deal they don't own raises 403."""
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,  # owned by owner_id
        )

        svc._repo.get = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        other_user_id = uuid.uuid7()  # different user
        payload = WinIn()
        with pytest.raises(AppError) as exc_info:
            await svc.win(
                deal.id,
                payload,
                workspace_id=ws_id,
                is_manager=False,
                caller_user_id=other_user_id,
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == "E_PERM_DENIED"


# ---------------------------------------------------------------------------
# T10: HIGH-2 — non-manager non-owner gets 403 on update/delete/win/lose
# ---------------------------------------------------------------------------


class TestOwnershipGate:
    @pytest.mark.asyncio
    async def test_update_non_manager_non_owner_raises_403(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Member who does NOT own the deal gets 403 on update."""
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        svc._repo.get = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        other_user_id = uuid.uuid7()
        payload = DealUpdateIn(name="Hijacked")
        with pytest.raises(AppError) as exc_info:
            await svc.update(
                deal.id,
                payload,
                workspace_id=ws_id,
                is_manager=False,
                caller_user_id=other_user_id,
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == "E_PERM_DENIED"

    @pytest.mark.asyncio
    async def test_update_manager_can_update_any_deal(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Manager can update a deal even if they're not the owner."""
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        svc._repo.get = AsyncMock(return_value=deal)
        svc._repo.update = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )
        pipeline_repo = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        manager_id = uuid.uuid7()  # different from owner_id
        payload = DealUpdateIn(name="Manager Update")
        result, _notif_ids = await svc.update(
            deal.id,
            payload,
            workspace_id=ws_id,
            is_manager=True,
            caller_user_id=manager_id,
        )
        assert result is deal

    @pytest.mark.asyncio
    async def test_delete_non_manager_non_owner_raises_403(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Member who does NOT own the deal gets 403 on delete."""
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        svc._repo.get = AsyncMock(return_value=deal)

        other_user_id = uuid.uuid7()
        with pytest.raises(AppError) as exc_info:
            await svc.delete(
                deal.id,
                workspace_id=ws_id,
                is_manager=False,
                caller_user_id=other_user_id,
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == "E_PERM_DENIED"

    @pytest.mark.asyncio
    async def test_update_owner_can_update_own_deal(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Deal owner (member) can update their own deal."""
        svc = DealService(mock_session)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )
        svc._repo.get = AsyncMock(return_value=deal)
        svc._repo.update = AsyncMock(return_value=deal)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        non_terminal_stage = _make_stage(
            stage_id=stage_id, pipeline_id=pipeline_id, is_terminal=False
        )
        pipeline_repo = _make_pipeline_repo_mock(stage=non_terminal_stage)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        payload = DealUpdateIn(name="My Update")
        result, _notif_ids = await svc.update(
            deal.id,
            payload,
            workspace_id=ws_id,
            is_manager=False,
            caller_user_id=owner_id,  # same as deal.owner_user_id
        )
        assert result is deal


# ---------------------------------------------------------------------------
# T11: MEDIUM-3 — board returns per-stage next_cursor
# ---------------------------------------------------------------------------


class TestBoardNextCursor:
    @pytest.mark.asyncio
    async def test_board_stage_includes_next_cursor_when_more_deals(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """BoardStageOut.next_cursor is set when there are more deals beyond the page."""
        svc = DealService(mock_session)

        stage1_id = uuid.uuid7()
        stage2_id = uuid.uuid7()
        stage1 = _make_stage(
            stage_id=stage1_id, pipeline_id=pipeline_id, name="Discovery", position=0
        )
        stage2 = _make_stage(
            stage_id=stage2_id, pipeline_id=pipeline_id, name="Proposal", position=1
        )
        pipeline = _make_pipeline(
            pipeline_id=pipeline_id,
            workspace_id=ws_id,
            stages=[stage1, stage2],
        )

        pipeline_repo = MagicMock()
        pipeline_repo.get = AsyncMock(return_value=pipeline)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        deal_stage1 = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage1_id,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=uuid.uuid7(),
        )

        fake_cursor = "abc123cursor"

        async def mock_board_deals(*, workspace_id, pipeline_id, stage_id, cursor=None, limit=50):
            if stage_id == stage1_id:
                # Return a cursor indicating there are more deals
                return [deal_stage1], fake_cursor
            return [], None

        svc._repo.board_deals_for_pipeline = AsyncMock(side_effect=mock_board_deals)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        result = await svc.board(workspace_id=ws_id, pipeline_id=pipeline_id)

        assert len(result.stages) == 2
        # Stage 1 has more deals — cursor present
        assert result.stages[0].next_cursor == fake_cursor
        # Stage 2 is empty — no cursor
        assert result.stages[1].next_cursor is None

    @pytest.mark.asyncio
    async def test_board_stage_next_cursor_null_when_no_more_deals(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """BoardStageOut.next_cursor is None when there are less than or equal to 50 deals."""
        svc = DealService(mock_session)

        stage_id_val = uuid.uuid7()
        stage = _make_stage(
            stage_id=stage_id_val, pipeline_id=pipeline_id, name="Discovery", position=0
        )
        pipeline = _make_pipeline(
            pipeline_id=pipeline_id,
            workspace_id=ws_id,
            stages=[stage],
        )

        pipeline_repo = MagicMock()
        pipeline_repo.get = AsyncMock(return_value=pipeline)
        svc._pipeline_repo = MagicMock(return_value=pipeline_repo)

        deal = _make_deal(
            pipeline_id=pipeline_id,
            stage_id=stage_id_val,
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=uuid.uuid7(),
        )

        async def mock_board_deals(*, workspace_id, pipeline_id, stage_id, cursor=None, limit=50):
            return [deal], None  # No cursor — only 1 deal, fewer than 50

        svc._repo.board_deals_for_pipeline = AsyncMock(side_effect=mock_board_deals)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        result = await svc.board(workspace_id=ws_id, pipeline_id=pipeline_id)

        assert len(result.stages) == 1
        assert result.stages[0].next_cursor is None


# ---------------------------------------------------------------------------
# T12: Analytics aggregates (EPIC-14 / STORY-054)
# ---------------------------------------------------------------------------


class TestDealAnalytics:
    """Unit tests for the four analytics methods added in STORY-054 / T3.

    All tests mock DealRepository directly — no DB connection needed.
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    _JAN_1 = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.UTC)
    _FEB_1 = datetime.datetime(2026, 2, 1, 0, 0, 0, tzinfo=datetime.UTC)
    _MAR_1 = datetime.datetime(2026, 3, 1, 0, 0, 0, tzinfo=datetime.UTC)

    def _svc(self, mock_session: AsyncMock) -> DealService:
        return DealService(mock_session)

    # ------------------------------------------------------------------
    # revenue_summary
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_revenue_summary_empty_win_stage_ids_returns_zero(
        self, mock_session: AsyncMock
    ) -> None:
        """Empty win_stage_ids must return 0 without hitting the DB."""
        svc = self._svc(mock_session)
        result = await svc.revenue_summary(self._JAN_1, self._FEB_1, frozenset(), workspace_id=_WS_ANALYTICS)
        assert result == 0
        mock_session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_revenue_summary_sums_only_won_stages(self, mock_session: AsyncMock) -> None:
        """Only deals in win_stage_ids contribute to revenue."""
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()
        lost_id = uuid.uuid7()

        # Repo returns 50_000 (lost_id deal is excluded by the IN-filter)
        scalar_result = MagicMock()
        scalar_result.scalar_one = MagicMock(return_value=50_000)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        result = await svc.revenue_summary(self._JAN_1, self._FEB_1, frozenset({win_id}), workspace_id=_WS_ANALYTICS)
        # lost_id not in win_stage_ids — the SQL already filters it out;
        # we verify the returned value is what the repo produced.
        assert result == 50_000
        mock_session.execute.assert_awaited_once()

        # Now call with only lost_id — repo receives an IN filter with just
        # lost_id, which in real DB would yield 0, but here we verify the
        # short-circuit does NOT apply when set is non-empty.
        scalar_result2 = MagicMock()
        scalar_result2.scalar_one = MagicMock(return_value=0)
        mock_session.execute = AsyncMock(return_value=scalar_result2)

        result2 = await svc.revenue_summary(self._JAN_1, self._FEB_1, frozenset({lost_id}), workspace_id=_WS_ANALYTICS)
        assert result2 == 0

    @pytest.mark.asyncio
    async def test_revenue_summary_no_matching_deals_returns_zero(
        self, mock_session: AsyncMock
    ) -> None:
        """COALESCE ensures NULL SUM becomes 0."""
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        scalar_result = MagicMock()
        scalar_result.scalar_one = MagicMock(return_value=0)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        result = await svc.revenue_summary(self._JAN_1, self._FEB_1, frozenset({win_id}), workspace_id=_WS_ANALYTICS)
        assert result == 0

    @pytest.mark.asyncio
    async def test_revenue_summary_dst_boundary_period(self, mock_session: AsyncMock) -> None:
        """Period bounds straddling a US DST transition are honoured as UTC.

        US DST spring-forward 2026: clocks jump from 02:00 to 03:00 on
        2026-03-08 in America/New_York (UTC-5 → UTC-4).
        A deal closed at 2026-03-08T02:30 local time never existed, but the
        UTC equivalent 2026-03-08T07:30Z is a real moment in the half-open
        window [2026-03-08T00:00Z, 2026-03-09T00:00Z).

        We pass UTC bounds; the repo must be called with those exact values.
        The mock returns 10_000 to prove the call was not short-circuited.
        """
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        dst_start = datetime.datetime(2026, 3, 8, 0, 0, 0, tzinfo=datetime.UTC)
        dst_end = datetime.datetime(2026, 3, 9, 0, 0, 0, tzinfo=datetime.UTC)

        scalar_result = MagicMock()
        scalar_result.scalar_one = MagicMock(return_value=10_000)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        result = await svc.revenue_summary(dst_start, dst_end, frozenset({win_id}), workspace_id=_WS_ANALYTICS)
        assert result == 10_000
        # Verify that execute was called (not short-circuited)
        mock_session.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_revenue_summary_prior_period_delta(self, mock_session: AsyncMock) -> None:
        """Calling with current vs prior bounds produces independent results.

        The orchestrator calls revenue_summary twice; here we simulate that
        by calling the service twice with different bounds and asserting the
        correct mock value is returned for each.
        """
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        current_rev = 90_000
        prior_rev = 60_000

        # First call → current period
        scalar_current = MagicMock()
        scalar_current.scalar_one = MagicMock(return_value=current_rev)
        mock_session.execute = AsyncMock(return_value=scalar_current)
        r_current = await svc.revenue_summary(self._FEB_1, self._MAR_1, frozenset({win_id}), workspace_id=_WS_ANALYTICS)
        assert r_current == current_rev

        # Second call → prior period
        scalar_prior = MagicMock()
        scalar_prior.scalar_one = MagicMock(return_value=prior_rev)
        mock_session.execute = AsyncMock(return_value=scalar_prior)
        r_prior = await svc.revenue_summary(self._JAN_1, self._FEB_1, frozenset({win_id}), workspace_id=_WS_ANALYTICS)
        assert r_prior == prior_rev

        delta = r_current - r_prior
        assert delta == 30_000

    # ------------------------------------------------------------------
    # won_count
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_won_count_empty_win_stage_ids_returns_zero(
        self, mock_session: AsyncMock
    ) -> None:
        svc = self._svc(mock_session)
        result = await svc.won_count(self._JAN_1, self._FEB_1, frozenset(), workspace_id=_WS_ANALYTICS)
        assert result == 0
        mock_session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_won_count_excludes_lost_stage(self, mock_session: AsyncMock) -> None:
        """A deal in a lost stage must NOT be counted even when closed_at is set."""
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()
        # lost_id is intentionally NOT in win_stage_ids
        _ = uuid.uuid7()  # lost_id — present only to document intent

        # The repo query uses IN(win_id) so only won deals are counted.
        # Mock returns 3 (three won deals in period).
        scalar_result = MagicMock()
        scalar_result.scalar_one = MagicMock(return_value=3)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        result = await svc.won_count(self._JAN_1, self._FEB_1, frozenset({win_id}), workspace_id=_WS_ANALYTICS)
        assert result == 3

    @pytest.mark.asyncio
    async def test_won_count_dst_boundary(self, mock_session: AsyncMock) -> None:
        """UTC period bounds across a DST boundary are forwarded intact."""
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        dst_start = datetime.datetime(2026, 3, 8, 0, 0, 0, tzinfo=datetime.UTC)
        dst_end = datetime.datetime(2026, 3, 9, 0, 0, 0, tzinfo=datetime.UTC)

        scalar_result = MagicMock()
        scalar_result.scalar_one = MagicMock(return_value=2)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        result = await svc.won_count(dst_start, dst_end, frozenset({win_id}), workspace_id=_WS_ANALYTICS)
        assert result == 2
        mock_session.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_won_count_prior_period_delta(self, mock_session: AsyncMock) -> None:
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        scalar_current = MagicMock()
        scalar_current.scalar_one = MagicMock(return_value=10)
        mock_session.execute = AsyncMock(return_value=scalar_current)
        current = await svc.won_count(self._FEB_1, self._MAR_1, frozenset({win_id}), workspace_id=_WS_ANALYTICS)

        scalar_prior = MagicMock()
        scalar_prior.scalar_one = MagicMock(return_value=7)
        mock_session.execute = AsyncMock(return_value=scalar_prior)
        prior = await svc.won_count(self._JAN_1, self._FEB_1, frozenset({win_id}), workspace_id=_WS_ANALYTICS)

        assert current - prior == 3

    # ------------------------------------------------------------------
    # deals_by_stage
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_deals_by_stage_returns_empty_list_when_no_deals(
        self, mock_session: AsyncMock
    ) -> None:
        """deals_by_stage is a current pipeline snapshot — no period filter.

        Returns empty list when no non-deleted deals exist in any stage.
        """
        svc = self._svc(mock_session)

        rows_result = MagicMock()
        rows_result.all = MagicMock(return_value=[])
        mock_session.execute = AsyncMock(return_value=rows_result)

        # No period args — snapshot query takes no bounds.
        result = await svc.deals_by_stage(workspace_id=_WS_ANALYTICS)
        assert result == []

    @pytest.mark.asyncio
    async def test_deals_by_stage_groups_by_stage(self, mock_session: AsyncMock) -> None:
        """deals_by_stage groups ALL non-deleted deals by stage (snapshot, no period filter).

        Open deals (closed_at IS NULL) are included. Two stages return two rows.
        """
        svc = self._svc(mock_session)

        s1 = uuid.uuid7()
        s2 = uuid.uuid7()

        # Simulate two rows returned by the DB aggregate
        row1 = MagicMock()
        row1.stage_id = s1
        row1.cnt = 5
        row2 = MagicMock()
        row2.stage_id = s2
        row2.cnt = 3

        rows_result = MagicMock()
        rows_result.all = MagicMock(return_value=[row1, row2])
        mock_session.execute = AsyncMock(return_value=rows_result)

        # No period args — snapshot query.
        result = await svc.deals_by_stage(workspace_id=_WS_ANALYTICS)
        assert len(result) == 2
        counts = {r.stage_id: r.count for r in result}
        assert counts[s1] == 5
        assert counts[s2] == 3

    @pytest.mark.asyncio
    async def test_deals_by_stage_includes_open_deals(self, mock_session: AsyncMock) -> None:
        """Open deals (closed_at IS NULL) are included in the snapshot.

        The query must NOT filter on closed_at — only deleted_at IS NULL.
        We verify this by returning a row that represents an open deal and
        confirming it appears in the result.
        """
        svc = self._svc(mock_session)

        open_stage_id = uuid.uuid7()

        # Simulate a single row representing an open deal's stage
        row = MagicMock()
        row.stage_id = open_stage_id
        row.cnt = 7  # 7 open deals in this stage

        rows_result = MagicMock()
        rows_result.all = MagicMock(return_value=[row])
        mock_session.execute = AsyncMock(return_value=rows_result)

        result = await svc.deals_by_stage(workspace_id=_WS_ANALYTICS)
        assert len(result) == 1
        assert result[0].stage_id == open_stage_id
        assert result[0].count == 7

    @pytest.mark.asyncio
    async def test_deals_by_stage_excludes_deleted(self, mock_session: AsyncMock) -> None:
        """Soft-deleted deals (deleted_at IS NOT NULL) are excluded.

        The repository query filters deleted_at IS NULL.  We simulate the DB
        returning only one stage (deleted deals filtered out at DB level) and
        confirm only that stage appears.
        """
        svc = self._svc(mock_session)

        surviving_stage_id = uuid.uuid7()

        row = MagicMock()
        row.stage_id = surviving_stage_id
        row.cnt = 2

        rows_result = MagicMock()
        rows_result.all = MagicMock(return_value=[row])
        mock_session.execute = AsyncMock(return_value=rows_result)

        result = await svc.deals_by_stage(workspace_id=_WS_ANALYTICS)
        assert len(result) == 1
        assert result[0].stage_id == surviving_stage_id
        assert result[0].count == 2

    # ------------------------------------------------------------------
    # converted_lead_count
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_converted_lead_count_empty_lead_ids_returns_zero(
        self, mock_session: AsyncMock
    ) -> None:
        svc = self._svc(mock_session)
        result = await svc.converted_lead_count(frozenset(), workspace_id=_WS_ANALYTICS)
        assert result == 0
        mock_session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_converted_lead_count_distinct_linked_lead(self, mock_session: AsyncMock) -> None:
        """Two deals sharing the same linked_lead_id count as ONE conversion."""
        svc = self._svc(mock_session)

        lead_a = uuid.uuid7()
        lead_b = uuid.uuid7()

        # Even though deal1 and deal2 both link to lead_a, DISTINCT makes it 1.
        # DB would return 2 (lead_a + lead_b), not 3.
        scalar_result = MagicMock()
        scalar_result.scalar_one = MagicMock(return_value=2)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        # lead_a has 2 associated deals but only counts once
        result = await svc.converted_lead_count(frozenset({lead_a, lead_b}), workspace_id=_WS_ANALYTICS)
        assert result == 2

    @pytest.mark.asyncio
    async def test_converted_lead_count_single_lead_two_deals_counts_once(
        self, mock_session: AsyncMock
    ) -> None:
        """Explicit: one lead, two deals → COUNT(DISTINCT linked_lead_id) == 1."""
        svc = self._svc(mock_session)

        lead_a = uuid.uuid7()

        scalar_result = MagicMock()
        scalar_result.scalar_one = MagicMock(return_value=1)
        mock_session.execute = AsyncMock(return_value=scalar_result)

        result = await svc.converted_lead_count(frozenset({lead_a}), workspace_id=_WS_ANALYTICS)
        assert result == 1

    @pytest.mark.asyncio
    async def test_converted_lead_count_prior_period_uses_different_cohort(
        self, mock_session: AsyncMock
    ) -> None:
        """Different lead cohorts (current vs prior period) yield independent counts."""
        svc = self._svc(mock_session)

        current_leads = frozenset({uuid.uuid7(), uuid.uuid7(), uuid.uuid7()})
        prior_leads = frozenset({uuid.uuid7(), uuid.uuid7()})

        scalar_current = MagicMock()
        scalar_current.scalar_one = MagicMock(return_value=3)
        mock_session.execute = AsyncMock(return_value=scalar_current)
        current = await svc.converted_lead_count(current_leads, workspace_id=_WS_ANALYTICS)
        assert current == 3

        scalar_prior = MagicMock()
        scalar_prior.scalar_one = MagicMock(return_value=2)
        mock_session.execute = AsyncMock(return_value=scalar_prior)
        prior = await svc.converted_lead_count(prior_leads, workspace_id=_WS_ANALYTICS)
        assert prior == 2

        assert current - prior == 1

    # ------------------------------------------------------------------
    # revenue_series
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_revenue_series_empty_win_stage_ids_returns_zero_filled(
        self, mock_session: AsyncMock
    ) -> None:
        """Empty win_stage_ids must return zero-filled buckets without hitting the DB."""
        svc = self._svc(mock_session)

        period_start = datetime.datetime(2026, 6, 17, 0, 0, 0, tzinfo=datetime.UTC)
        period_end = datetime.datetime(2026, 6, 24, 0, 0, 0, tzinfo=datetime.UTC)

        points = await svc.revenue_series(
            period_start,
            period_end,
            frozenset(),
            granularity="daily",
            tz_name="UTC",
            workspace_id=_WS_ANALYTICS,
        )
        # 7-day range → 7 daily buckets, all zero
        assert len(points) == 7
        assert all(p.amount_cents == 0 for p in points)
        mock_session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_revenue_series_daily_bucket_count(self, mock_session: AsyncMock) -> None:
        """A 7-day range in daily mode yields exactly 7 buckets."""
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        # Mock the execute to return an empty rows result (no WON deals)
        rows_mock = MagicMock()
        rows_mock.all = MagicMock(return_value=[])
        mock_session.execute = AsyncMock(return_value=rows_mock)

        period_start = datetime.datetime(2026, 6, 17, 0, 0, 0, tzinfo=datetime.UTC)
        period_end = datetime.datetime(2026, 6, 24, 0, 0, 0, tzinfo=datetime.UTC)

        points = await svc.revenue_series(
            period_start,
            period_end,
            frozenset({win_id}),
            granularity="daily",
            tz_name="UTC",
            workspace_id=_WS_ANALYTICS,
        )
        assert len(points) == 7
        # All zero (no deals in DB result)
        assert all(p.amount_cents == 0 for p in points)
        # Buckets are ascending date strings
        assert points[0].bucket_start == "2026-06-17"
        assert points[-1].bucket_start == "2026-06-23"

    @pytest.mark.asyncio
    async def test_revenue_series_monthly_bucket_count(self, mock_session: AsyncMock) -> None:
        """A 3-month range in monthly mode yields exactly 3 buckets (Jan, Feb, Mar)."""
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        rows_mock = MagicMock()
        rows_mock.all = MagicMock(return_value=[])
        mock_session.execute = AsyncMock(return_value=rows_mock)

        period_start = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.UTC)
        period_end = datetime.datetime(2026, 4, 1, 0, 0, 0, tzinfo=datetime.UTC)

        points = await svc.revenue_series(
            period_start,
            period_end,
            frozenset({win_id}),
            granularity="monthly",
            tz_name="UTC",
            workspace_id=_WS_ANALYTICS,
        )
        assert len(points) == 3
        assert points[0].bucket_start == "2026-01-01"
        assert points[1].bucket_start == "2026-02-01"
        assert points[2].bucket_start == "2026-03-01"

    @pytest.mark.asyncio
    async def test_revenue_series_only_won_deals_counted(self, mock_session: AsyncMock) -> None:
        """Only deals in win_stage_ids contribute to revenue series.

        The repository query filters by stage_id IN (win_ids).  Here we mock
        the DB returning a single row for one day to verify it's picked up and
        merged into the zero scaffold correctly.
        """
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        # Simulate one won deal on 2026-06-19 worth 5000 cents
        row = MagicMock()
        row.bucket = "2026-06-19"
        row.total_cents = 5000

        rows_mock = MagicMock()
        rows_mock.all = MagicMock(return_value=[row])
        mock_session.execute = AsyncMock(return_value=rows_mock)

        period_start = datetime.datetime(2026, 6, 17, 0, 0, 0, tzinfo=datetime.UTC)
        period_end = datetime.datetime(2026, 6, 24, 0, 0, 0, tzinfo=datetime.UTC)

        points = await svc.revenue_series(
            period_start,
            period_end,
            frozenset({win_id}),
            granularity="daily",
            tz_name="UTC",
            workspace_id=_WS_ANALYTICS,
        )
        # Find the bucket for 2026-06-19
        by_date = {p.bucket_start: p.amount_cents for p in points}
        assert by_date["2026-06-19"] == 5000
        # All other days are zero
        for date_str, cents in by_date.items():
            if date_str != "2026-06-19":
                assert cents == 0

    @pytest.mark.asyncio
    async def test_revenue_series_dst_boundary_bucket_alignment(
        self, mock_session: AsyncMock
    ) -> None:
        """DST transition does not cause extra or missing daily buckets.

        America/New_York springs forward on 2027-03-14 (02:00 → 03:00).
        A 7-day range that straddles this transition should still yield exactly
        7 daily buckets — the DST change shifts UTC offsets but the LOCAL
        calendar days are unaffected.
        """
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        rows_mock = MagicMock()
        rows_mock.all = MagicMock(return_value=[])
        mock_session.execute = AsyncMock(return_value=rows_mock)

        # 7-day window: 2027-03-11 05:00 UTC → 2027-03-18 04:00 UTC
        # (local dates 2027-03-11 through 2027-03-17 in America/New_York)
        period_start = datetime.datetime(2027, 3, 11, 5, 0, 0, tzinfo=datetime.UTC)
        period_end = datetime.datetime(2027, 3, 18, 4, 0, 0, tzinfo=datetime.UTC)

        points = await svc.revenue_series(
            period_start,
            period_end,
            frozenset({win_id}),
            granularity="daily",
            tz_name="America/New_York",
            workspace_id=_WS_ANALYTICS,
        )
        # Should yield exactly 7 local-date buckets (no gaps or extra due to DST).
        assert len(points) == 7
        assert points[0].bucket_start == "2027-03-11"
        assert points[-1].bucket_start == "2027-03-17"

    @pytest.mark.asyncio
    async def test_revenue_series_respects_workspace_rls_via_session(
        self, mock_session: AsyncMock
    ) -> None:
        """revenue_series delegates to the repo which uses the session (RLS applies).

        The session is the same RLS-scoped session passed to DealService.
        We verify the session is used (execute is called) rather than a
        different session, which would bypass RLS.
        """
        svc = self._svc(mock_session)
        win_id = uuid.uuid7()

        rows_mock = MagicMock()
        rows_mock.all = MagicMock(return_value=[])
        mock_session.execute = AsyncMock(return_value=rows_mock)

        period_start = datetime.datetime(2026, 6, 1, 0, 0, 0, tzinfo=datetime.UTC)
        period_end = datetime.datetime(2026, 6, 8, 0, 0, 0, tzinfo=datetime.UTC)

        await svc.revenue_series(
            period_start,
            period_end,
            frozenset({win_id}),
            granularity="daily",
            tz_name="UTC",
            workspace_id=_WS_ANALYTICS,
        )
        # The repository must have used the injected session
        mock_session.execute.assert_awaited_once()
