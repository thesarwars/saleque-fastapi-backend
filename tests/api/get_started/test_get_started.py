"""Tests for the Get Started checklist (EPIC-16 STORY-060).

Covers:
  * GetStartedService milestone computation (unit, sub-services mocked).
  * GET /api/internal/get-started/state route (auth + payload shape).
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.get_started.service import GetStartedService

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()


# ---------------------------------------------------------------------------
# Service unit tests
# ---------------------------------------------------------------------------


def _stage(position: int, deleted: bool = False):
    s = MagicMock()
    s.id = uuid.uuid7()
    s.position = position
    s.deleted_at = object() if deleted else None
    return s


def _pipeline(stages):
    p = MagicMock()
    p.stages = stages
    return p


async def _run_state(
    *,
    lead_count: int,
    advanced_count: int,
    invite_count: int,
    inbound_count: int,
    pipelines,
):
    """Construct a GetStartedService with every sub-service patched."""
    session = AsyncMock()
    svc = GetStartedService(session)

    lead_svc = MagicMock()
    lead_svc.count_all = AsyncMock(return_value=lead_count)
    deal_svc = MagicMock()
    deal_svc.count_deals_not_in_stage_ids = AsyncMock(return_value=advanced_count)
    invite_svc = MagicMock()
    invite_svc.count_sent = AsyncMock(return_value=invite_count)
    activity_svc = MagicMock()
    activity_svc.count_inbound_emails = AsyncMock(return_value=inbound_count)
    pipeline_svc = MagicMock()
    pipeline_svc.list = AsyncMock(return_value=pipelines)

    with (
        patch("app.modules.get_started.service.LeadService", return_value=lead_svc),
        patch("app.modules.get_started.service.DealService", return_value=deal_svc),
        patch("app.modules.get_started.service.InviteService", return_value=invite_svc),
        patch("app.modules.get_started.service.ActivityService", return_value=activity_svc),
        patch("app.modules.get_started.service.PipelineService", return_value=pipeline_svc),
    ):
        return await svc.state(workspace_id=_WS_ID, organization_id=_ORG_ID), deal_svc


@pytest.mark.asyncio
async def test_fresh_workspace_only_calendar_soft_complete() -> None:
    state, _ = await _run_state(
        lead_count=0,
        advanced_count=0,
        invite_count=0,
        inbound_count=0,
        pipelines=[_pipeline([_stage(0), _stage(1)])],
    )
    by_key = {m.key: m for m in state.milestones}
    assert by_key["create_lead"].completed is False
    assert by_key["advance_deal"].completed is False
    assert by_key["invite_teammate"].completed is False
    assert by_key["connect_inbox"].completed is False
    # Calendar is Post-MVP: soft-completed at MVP.
    assert by_key["connect_calendar"].completed is True
    assert by_key["connect_calendar"].soft is True
    assert state.completed_count == 1
    assert state.total == 5
    assert state.percent == 20


@pytest.mark.asyncio
async def test_all_milestones_complete() -> None:
    state, _ = await _run_state(
        lead_count=3,
        advanced_count=2,
        invite_count=1,
        inbound_count=5,
        pipelines=[_pipeline([_stage(0), _stage(1)])],
    )
    assert all(m.completed for m in state.milestones)
    assert state.completed_count == 5
    assert state.percent == 100


@pytest.mark.asyncio
async def test_first_stage_ids_excludes_deleted_and_takes_min_position() -> None:
    # First (live) stage has position 1 because position-0 stage is deleted.
    deleted_first = _stage(0, deleted=True)
    live_first = _stage(1)
    live_second = _stage(2)
    _state, deal_svc = await _run_state(
        lead_count=0,
        advanced_count=0,
        invite_count=0,
        inbound_count=0,
        pipelines=[_pipeline([deleted_first, live_first, live_second])],
    )
    # The exclude set passed to the deal service must be exactly {live_first.id}.
    called_arg = deal_svc.count_deals_not_in_stage_ids.call_args.args[0]
    assert called_arg == frozenset({live_first.id})


# ---------------------------------------------------------------------------
# Route tests
# ---------------------------------------------------------------------------


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


def _make_claims() -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=["owner"],
        jti=str(uuid.uuid7()),
    )


@pytest.mark.asyncio
async def test_get_started_state_no_auth_returns_401() -> None:
    app = create_app()

    async def _mock_db():
        yield AsyncMock()

    app.dependency_overrides[get_db] = _mock_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/get-started/state")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_get_started_state_returns_payload() -> None:
    app = create_app()
    app.dependency_overrides[get_current_user] = _make_user
    app.dependency_overrides[get_access_claims] = _make_claims

    async def _mock_db():
        yield AsyncMock()

    app.dependency_overrides[get_db] = _mock_db

    fake_state = {
        "milestones": [
            {
                "key": "create_lead",
                "title": "Create your first lead",
                "description": "x",
                "completed": True,
                "soft": False,
            }
        ],
        "completed_count": 1,
        "total": 5,
        "percent": 20,
    }

    class _MockSvc:
        def __init__(self, session):
            pass

        async def state(self, *, workspace_id, organization_id):
            from app.modules.get_started.schemas import GetStartedStateOut

            return GetStartedStateOut.model_validate(fake_state)

    import app.modules.get_started.api.internal as gs_api

    original = gs_api.GetStartedService
    gs_api.GetStartedService = _MockSvc
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/get-started/state")
    finally:
        gs_api.GetStartedService = original
        app.dependency_overrides.clear()

    assert response.status_code == 200
    data = response.json()
    assert data["percent"] == 20
    assert data["total"] == 5
    assert data["milestones"][0]["key"] == "create_lead"
