"""Tests for deal-endpoint → integration-event wiring — EPIC-24, STORY-075 (T8).

Test inventory
--------------
 1.  test_update_deal_stage_change_enqueues_dispatch_event
       PATCH /deals/{id} with stage_id → dispatch_event.delay called with DEAL_STAGE_CHANGED.
 2.  test_update_deal_no_stage_change_does_not_enqueue
       PATCH /deals/{id} without stage_id → dispatch_event.delay NOT called.
 3.  test_win_deal_enqueues_deal_won
       POST /deals/{id}/win → dispatch_event.delay called with DEAL_WON.
 4.  test_lose_deal_enqueues_deal_lost
       POST /deals/{id}/lose → dispatch_event.delay called with DEAL_LOST.
 5.  test_enqueue_failure_does_not_break_deal_mutation
       If dispatch_event.delay raises, the deal response still returns 200.

Approach:
- DealService patched to return a pre-built DealOut.
- dispatch_event patched at the module level (app.workers.tasks.integrations.dispatch_event)
  so that _enqueue_integration_event picks up the mock when it does its local import.
- enqueue_search_index patched so no Celery task fires.

UUIDs are always uuid.uuid7() per project convention.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.deal.events import DEAL_LOST, DEAL_STAGE_CHANGED, DEAL_WON
from app.modules.deal.schemas import DealOut
from httpx import ASGITransport, AsyncClient

# ---------------------------------------------------------------------------
# Shared UUIDs (UUIDv7 per project convention)
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_DEAL_ID = uuid.uuid7()
_PIPELINE_ID = uuid.uuid7()
_STAGE_ID = uuid.uuid7()
_NEW_STAGE_ID = uuid.uuid7()


# ---------------------------------------------------------------------------
# Helpers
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


async def _mock_get_db() -> Any:
    session = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    # SQLAlchemy session.add() is synchronous; override to avoid "coroutine never awaited"
    # warnings when AuditLogRepository calls self._session.add(entry).
    session.add = MagicMock(return_value=None)
    yield session


def _make_deal_app() -> Any:
    app = create_app()
    user = _make_user()
    claims = _make_claims()
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


def _make_deal_out(*, stage_id: uuid.UUID | None = None) -> DealOut:
    now = datetime.datetime.now(datetime.UTC)
    return DealOut(
        id=_DEAL_ID,
        organization_id=_ORG_ID,
        workspace_id=_WS_ID,
        owner_user_id=_USER_ID,
        name="Wired Deal",
        pipeline_id=_PIPELINE_ID,
        stage_id=stage_id or _STAGE_ID,
        amount_cents=10000,
        currency="USD",
        priority="Medium",
        created_at=now,
        updated_at=now,
    )


# ---------------------------------------------------------------------------
# 1. PATCH with stage change → DEAL_STAGE_CHANGED enqueued
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_deal_stage_change_enqueues_dispatch_event() -> None:
    """PATCH /deals/{id} with stage_id in body enqueues DEAL_STAGE_CHANGED."""
    app = _make_deal_app()
    deal_out = _make_deal_out(stage_id=_NEW_STAGE_ID)

    with (
        patch("app.modules.deal.api.internal.DealService") as MockSvc,
        patch("app.modules.deal.api.internal.enqueue_search_index"),
        patch("app.workers.tasks.integrations.dispatch_event") as mock_dispatch,
    ):
        instance = AsyncMock()
        instance.update = AsyncMock(return_value=(deal_out, []))
        MockSvc.return_value = instance
        mock_dispatch.delay = MagicMock(return_value=None)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.patch(
                f"/api/internal/deals/{_DEAL_ID}",
                json={"name": "Wired Deal", "stage_id": str(_NEW_STAGE_ID)},
            )

    assert response.status_code == 200, response.text
    mock_dispatch.delay.assert_called_once()
    call_args = mock_dispatch.delay.call_args.args
    # args: workspace_id, organization_id, event_kind, payload
    assert call_args[0] == str(_WS_ID)
    assert call_args[1] == str(_ORG_ID)
    assert call_args[2] == DEAL_STAGE_CHANGED
    payload = call_args[3]
    assert payload["deal_id"] == str(_DEAL_ID)


# ---------------------------------------------------------------------------
# 2. PATCH without stage change → NO dispatch_event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_deal_no_stage_change_does_not_enqueue() -> None:
    """PATCH /deals/{id} without stage_id must NOT enqueue an integration event."""
    app = _make_deal_app()
    deal_out = _make_deal_out()

    with (
        patch("app.modules.deal.api.internal.DealService") as MockSvc,
        patch("app.modules.deal.api.internal.enqueue_search_index"),
        patch("app.workers.tasks.integrations.dispatch_event") as mock_dispatch,
    ):
        instance = AsyncMock()
        instance.update = AsyncMock(return_value=(deal_out, []))
        MockSvc.return_value = instance
        mock_dispatch.delay = MagicMock(return_value=None)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.patch(
                f"/api/internal/deals/{_DEAL_ID}",
                # No stage_id → stage_changed=False
                json={"name": "Just a Name Change"},
            )

    assert response.status_code == 200, response.text
    mock_dispatch.delay.assert_not_called()


# ---------------------------------------------------------------------------
# 3. POST /win → DEAL_WON enqueued
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_win_deal_enqueues_deal_won() -> None:
    """POST /deals/{id}/win enqueues dispatch_event with DEAL_WON."""
    app = _make_deal_app()
    deal_out = _make_deal_out()

    with (
        patch("app.modules.deal.api.internal.DealService") as MockSvc,
        patch("app.modules.deal.api.internal.enqueue_search_index"),
        patch("app.workers.tasks.integrations.dispatch_event") as mock_dispatch,
    ):
        instance = AsyncMock()
        instance.win = AsyncMock(return_value=deal_out)
        MockSvc.return_value = instance
        mock_dispatch.delay = MagicMock(return_value=None)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/win",
                json={},
            )

    assert response.status_code == 200, response.text
    mock_dispatch.delay.assert_called_once()
    call_args = mock_dispatch.delay.call_args.args
    assert call_args[0] == str(_WS_ID)
    assert call_args[1] == str(_ORG_ID)
    assert call_args[2] == DEAL_WON
    payload = call_args[3]
    assert payload["deal_id"] == str(_DEAL_ID)
    assert payload["deal_name"] == "Wired Deal"


# ---------------------------------------------------------------------------
# 4. POST /lose → DEAL_LOST enqueued
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lose_deal_enqueues_deal_lost() -> None:
    """POST /deals/{id}/lose enqueues dispatch_event with DEAL_LOST."""
    app = _make_deal_app()
    deal_out = _make_deal_out()

    with (
        patch("app.modules.deal.api.internal.DealService") as MockSvc,
        patch("app.modules.deal.api.internal.enqueue_search_index"),
        patch("app.workers.tasks.integrations.dispatch_event") as mock_dispatch,
    ):
        instance = AsyncMock()
        instance.lose = AsyncMock(return_value=deal_out)
        MockSvc.return_value = instance
        mock_dispatch.delay = MagicMock(return_value=None)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/lose",
                json={"close_reason": "Budget eliminated"},
            )

    assert response.status_code == 200, response.text
    mock_dispatch.delay.assert_called_once()
    call_args = mock_dispatch.delay.call_args.args
    assert call_args[0] == str(_WS_ID)
    assert call_args[1] == str(_ORG_ID)
    assert call_args[2] == DEAL_LOST
    payload = call_args[3]
    assert payload["deal_id"] == str(_DEAL_ID)
    assert payload["deal_name"] == "Wired Deal"


# ---------------------------------------------------------------------------
# 5. dispatch_event.delay failure must not break deal mutation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enqueue_failure_does_not_break_deal_mutation() -> None:
    """If dispatch_event.delay raises, the deal response still returns 200."""
    app = _make_deal_app()
    deal_out = _make_deal_out()

    with (
        patch("app.modules.deal.api.internal.DealService") as MockSvc,
        patch("app.modules.deal.api.internal.enqueue_search_index"),
        patch("app.workers.tasks.integrations.dispatch_event") as mock_dispatch,
    ):
        instance = AsyncMock()
        instance.win = AsyncMock(return_value=deal_out)
        MockSvc.return_value = instance
        # delay raises a Celery connection error
        mock_dispatch.delay = MagicMock(side_effect=RuntimeError("Celery broker down"))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/win",
                json={},
            )

    # The deal endpoint must succeed despite the enqueue failure
    assert response.status_code == 200, response.text
