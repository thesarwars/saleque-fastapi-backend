"""API-layer tests for POST /api/internal/activities/inbound/email (STORY-038).

All DB sessions and ActivityService are mocked. Redis is injected via
monkeypatching app.modules.activity.api.internal.get_redis.

Coverage:
- Webhook secret auth (401)
- Missing tenant headers (422)
- SPF fail → 200 rejected (not 500)
- Rate-limit → 200 rejected
- Valid payload → 200 ok
- Workspace mismatch (anti-spoofing T20)
- RLS context set before DB access (T-RLS)
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.core.dependencies import get_db
from app.main import create_app
from httpx import ASGITransport, AsyncClient

_WEBHOOK_SECRET = "dev-webhook-secret"
_WS_ID = uuid.uuid7()
_ORG_ID = uuid.uuid7()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    session.execute = AsyncMock()
    yield session


def _make_app():
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    return app


def _inbound_headers() -> dict:
    return {
        "X-Webhook-Secret": _WEBHOOK_SECRET,
        "X-Workspace-Id": str(_WS_ID),
        "X-Organization-Id": str(_ORG_ID),
    }


def _base_payload(**kw) -> dict:
    base = {
        "from": "sender@example.com",
        "to": f"wsp-{_WS_ID}@in.saleque.app",
        "subject": "Hello",
        "text": "Body",
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# Auth / header validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_webhook_secret_returns_401() -> None:
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/activities/inbound/email",
            json=_base_payload(),
            headers={
                "X-Workspace-Id": str(_WS_ID),
                "X-Organization-Id": str(_ORG_ID),
            },
        )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_wrong_webhook_secret_returns_401() -> None:
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/activities/inbound/email",
            json=_base_payload(),
            headers={
                "X-Webhook-Secret": "wrong-secret",
                "X-Workspace-Id": str(_WS_ID),
                "X-Organization-Id": str(_ORG_ID),
            },
        )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_missing_workspace_header_returns_422() -> None:
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/activities/inbound/email",
            json=_base_payload(),
            headers={
                "X-Webhook-Secret": _WEBHOOK_SECRET,
                "X-Organization-Id": str(_ORG_ID),
                # X-Workspace-Id missing
            },
        )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_missing_org_header_returns_422() -> None:
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/activities/inbound/email",
            json=_base_payload(),
            headers={
                "X-Webhook-Secret": _WEBHOOK_SECRET,
                "X-Workspace-Id": str(_WS_ID),
                # X-Organization-Id missing
            },
        )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Valid request → 200 ok
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_valid_payload_returns_200_ok() -> None:
    app = _make_app()
    activity_id = uuid.uuid7()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_inbound_email = AsyncMock(
            return_value={"status": "ok", "id": str(activity_id), "parent_kind": "lead"}
        )
        MockSvc.return_value = instance

        with patch("app.modules.activity.api.internal.apply_session_rls", new=AsyncMock()):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/internal/activities/inbound/email",
                    json=_base_payload(),
                    headers=_inbound_headers(),
                )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["id"] == str(activity_id)
    assert data["parent_kind"] == "lead"


# ---------------------------------------------------------------------------
# SPF / DKIM rejection → 200 with rejected status (T17)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spf_fail_returns_200_rejected() -> None:
    """SPF fail must return HTTP 200 with rejected body (not 500, not non-2xx)."""
    app = _make_app()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_inbound_email = AsyncMock(
            return_value={"status": "rejected", "reason": "spf_fail"}
        )
        MockSvc.return_value = instance

        with patch("app.modules.activity.api.internal.apply_session_rls", new=AsyncMock()):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/internal/activities/inbound/email",
                    json=_base_payload(spf_result="fail"),
                    headers=_inbound_headers(),
                )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "rejected"
    assert data["reason"] == "spf_fail"


@pytest.mark.asyncio
async def test_dkim_fail_returns_200_rejected() -> None:
    app = _make_app()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_inbound_email = AsyncMock(
            return_value={"status": "rejected", "reason": "dkim_fail"}
        )
        MockSvc.return_value = instance

        with patch("app.modules.activity.api.internal.apply_session_rls", new=AsyncMock()):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/internal/activities/inbound/email",
                    json=_base_payload(dkim_result="fail"),
                    headers=_inbound_headers(),
                )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "rejected"
    assert data["reason"] == "dkim_fail"


# ---------------------------------------------------------------------------
# Rate-limit rejection → 200 rejected (T19)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limit_returns_200_rejected() -> None:
    app = _make_app()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_inbound_email = AsyncMock(
            return_value={"status": "rejected", "reason": "rate_limit_exceeded"}
        )
        MockSvc.return_value = instance

        with patch("app.modules.activity.api.internal.apply_session_rls", new=AsyncMock()):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/internal/activities/inbound/email",
                    json=_base_payload(),
                    headers=_inbound_headers(),
                )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "rejected"
    assert data["reason"] == "rate_limit_exceeded"


# ---------------------------------------------------------------------------
# Anti-spoofing (T20 R-06) — to-field workspace mismatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_to_field_workspace_mismatch_returns_200_rejected() -> None:
    """wsp-<different-id>@... in to field → workspace_mismatch rejection."""
    app = _make_app()
    different_ws = uuid.uuid7()

    with patch("app.modules.activity.api.internal.apply_session_rls", new=AsyncMock()):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/internal/activities/inbound/email",
                json=_base_payload(
                    to=f"wsp-{different_ws}@in.saleque.app"
                ),
                headers=_inbound_headers(),  # X-Workspace-Id is _WS_ID, different from to
            )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "rejected"
    assert data["reason"] == "workspace_mismatch"


@pytest.mark.asyncio
async def test_matching_to_field_workspace_passes() -> None:
    """wsp-<matching-id>@... in to field should NOT be rejected."""
    app = _make_app()
    activity_id = uuid.uuid7()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_inbound_email = AsyncMock(
            return_value={"status": "ok", "id": str(activity_id), "parent_kind": "unmatched"}
        )
        MockSvc.return_value = instance

        with patch("app.modules.activity.api.internal.apply_session_rls", new=AsyncMock()):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/internal/activities/inbound/email",
                    # to field matches X-Workspace-Id exactly
                    json=_base_payload(to=f"wsp-{_WS_ID}@in.saleque.app"),
                    headers=_inbound_headers(),
                )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# T-RLS — apply_session_rls called before service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rls_context_applied_before_service_call() -> None:
    """apply_session_rls must be awaited before create_inbound_email."""
    app = _make_app()
    call_order: list[str] = []

    async def fake_apply_rls(session, ctx=None):
        call_order.append("rls")

    activity_id = uuid.uuid7()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()

        async def fake_create(**kw):
            call_order.append("service")
            return {"status": "ok", "id": str(activity_id), "parent_kind": "unmatched"}

        instance.create_inbound_email = fake_create
        MockSvc.return_value = instance

        with patch(
            "app.modules.activity.api.internal.apply_session_rls",
            side_effect=fake_apply_rls,
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                await client.post(
                    "/api/internal/activities/inbound/email",
                    json=_base_payload(),
                    headers=_inbound_headers(),
                )

    assert call_order == ["rls", "service"], (
        f"Expected RLS before service call, got order: {call_order}"
    )


# ---------------------------------------------------------------------------
# Search index enqueue — post-commit wiring (T4 STORY-053)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inbound_email_ok_enqueues_search_upsert() -> None:
    """inbound_email with status=ok calls enqueue_search_index after commit."""
    app = _make_app()
    activity_id = uuid.uuid7()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc, patch(
        "app.modules.activity.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        instance.create_inbound_email = AsyncMock(
            return_value={"status": "ok", "id": str(activity_id), "parent_kind": "lead"}
        )
        MockSvc.return_value = instance

        with patch("app.modules.activity.api.internal.apply_session_rls", new=AsyncMock()):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/internal/activities/inbound/email",
                    json=_base_payload(),
                    headers=_inbound_headers(),
                )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    mock_enqueue.assert_called_once_with("activity", activity_id, _WS_ID, "upsert")


@pytest.mark.asyncio
async def test_inbound_email_rejected_does_not_enqueue_search() -> None:
    """inbound_email with status=rejected must NOT call enqueue_search_index."""
    app = _make_app()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc, patch(
        "app.modules.activity.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        instance.create_inbound_email = AsyncMock(
            return_value={"status": "rejected", "reason": "spf_fail"}
        )
        MockSvc.return_value = instance

        with patch("app.modules.activity.api.internal.apply_session_rls", new=AsyncMock()):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/internal/activities/inbound/email",
                    json=_base_payload(spf_result="fail"),
                    headers=_inbound_headers(),
                )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    mock_enqueue.assert_not_called()
