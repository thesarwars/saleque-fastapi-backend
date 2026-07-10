"""Web Push (VAPID) tests — EPIC-26 / STORY-070.

Covers three layers, all without touching a real push service or VAPID network:
  1. The push channel (``send_one``) — success, 410→PushGone, other→re-raise.
  2. The worker ``_deliver_push`` gating (VAPID off / user online) + send & 410-prune.
  3. The HTTP endpoints — vapid-public-key, subscribe, unsubscribe.
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db, get_user_agent
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.notification.channels import push as push_channel
from app.workers.tasks import notifications as nt
from httpx import ASGITransport, AsyncClient

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()


def _fake_notification() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid7(),
        payload={"title": "New task", "body": "You were assigned a task"},
        deep_link="/tasks/abc",
        event_kind="task.assigned",
    )


# ---------------------------------------------------------------------------
# 1. Push channel — send_one
# ---------------------------------------------------------------------------


def test_send_one_success() -> None:
    """A normal send returns without raising."""
    with patch("pywebpush.webpush") as mock_webpush:
        push_channel.send_one(
            {"endpoint": "https://push/e", "keys": {"p256dh": "p", "auth": "a"}},
            {"title": "t"},
        )
    mock_webpush.assert_called_once()


def test_send_one_410_raises_push_gone() -> None:
    """A 410 Gone from the push service surfaces as PushGone (→ prune)."""
    from pywebpush import WebPushException

    exc = WebPushException("gone")
    exc.response = SimpleNamespace(status_code=410)
    with patch("pywebpush.webpush", side_effect=exc), pytest.raises(push_channel.PushGone):
        push_channel.send_one({"endpoint": "e", "keys": {}}, {"title": "t"})


def test_send_one_other_error_reraises() -> None:
    """A non-410 transport error is re-raised unchanged (not PushGone)."""
    from pywebpush import WebPushException

    exc = WebPushException("boom")
    exc.response = SimpleNamespace(status_code=500)
    with patch("pywebpush.webpush", side_effect=exc), pytest.raises(WebPushException):
        push_channel.send_one({"endpoint": "e", "keys": {}}, {"title": "t"})


# ---------------------------------------------------------------------------
# 2. Worker _deliver_push — gating + send/prune
# ---------------------------------------------------------------------------


async def test_deliver_push_skipped_when_vapid_unconfigured() -> None:
    with patch("app.core.config.get_settings", return_value=SimpleNamespace(push_enabled=False)):
        result = await nt._deliver_push(
            AsyncMock(), _fake_notification(), _USER_ID, "nid"
        )
    assert result["skipped"] is True
    assert result["reason"] == "vapid_unconfigured"


async def test_deliver_push_skipped_when_user_online() -> None:
    with (
        patch("app.core.config.get_settings", return_value=SimpleNamespace(push_enabled=True)),
        patch("app.core.redis.worker_redis", return_value=AsyncMock()),
        patch("app.modules.realtime.presence.is_online", AsyncMock(return_value=True)),
    ):
        result = await nt._deliver_push(
            AsyncMock(), _fake_notification(), _USER_ID, "nid"
        )
    assert result["skipped"] is True
    assert result["reason"] == "user_online"


async def test_deliver_push_sends_and_prunes_gone() -> None:
    """Offline user: one healthy sub is delivered, one 410 sub is pruned."""
    sub_ok = SimpleNamespace(id=uuid.uuid7(), endpoint="e1", p256dh="p", auth="a")
    sub_gone = SimpleNamespace(id=uuid.uuid7(), endpoint="e2", p256dh="p", auth="a")

    repo = AsyncMock()
    repo.list_for_user = AsyncMock(return_value=[sub_ok, sub_gone])
    repo.touch_last_used = AsyncMock()
    repo.delete_by_endpoint = AsyncMock(return_value=1)

    def fake_send(info: dict, payload: dict) -> None:
        if info["endpoint"] == "e2":
            raise push_channel.PushGone("gone")

    with (
        patch("app.core.config.get_settings", return_value=SimpleNamespace(push_enabled=True)),
        patch("app.core.redis.worker_redis", return_value=AsyncMock()),
        patch("app.modules.realtime.presence.is_online", AsyncMock(return_value=False)),
        patch(
            "app.modules.realtime.repository.WebPushSubscriptionRepository",
            return_value=repo,
        ),
        patch("app.modules.notification.channels.push.send_one", side_effect=fake_send),
    ):
        result = await nt._deliver_push(
            AsyncMock(), _fake_notification(), _USER_ID, "nid"
        )

    assert result["sent"] == 1
    assert result["pruned"] == 1
    repo.delete_by_endpoint.assert_awaited_once_with("e2")
    repo.touch_last_used.assert_awaited_once_with(sub_id=sub_ok.id)


# ---------------------------------------------------------------------------
# 3. HTTP endpoints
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
        roles=["member"],
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db():  # type: ignore[no-untyped-def]
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _push_app():  # type: ignore[no-untyped-def]
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = _make_user
    app.dependency_overrides[get_access_claims] = _make_claims
    app.dependency_overrides[get_user_agent] = lambda: "pytest-UA"
    return app


async def test_get_vapid_public_key() -> None:
    app = _push_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/internal/push/vapid-public-key")
    assert r.status_code == 200
    assert r.json()["public_key"]  # non-empty (configured in .env)


async def test_subscribe_push_upserts() -> None:
    app = _push_app()
    sub = SimpleNamespace(
        id=uuid.uuid7(),
        endpoint="https://push/e",
        user_agent="pytest-UA",
        last_used_at=None,
        created_at=datetime.datetime.now(datetime.UTC),
    )
    with patch(
        "app.modules.realtime.api.internal.WebPushSubscriptionRepository"
    ) as MockRepo:
        inst = AsyncMock()
        inst.upsert_subscription = AsyncMock(return_value=sub)
        MockRepo.return_value = inst

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post(
                "/api/internal/push/subscribe",
                json={"endpoint": "https://push/e", "p256dh": "p", "auth": "a"},
            )

    assert r.status_code == 201
    assert r.json()["endpoint"] == "https://push/e"
    inst.upsert_subscription.assert_awaited_once()


async def test_unsubscribe_push_deletes_own_endpoint() -> None:
    app = _push_app()
    sub = SimpleNamespace(id=uuid.uuid7(), user_id=_USER_ID, endpoint="https://push/e")
    with patch(
        "app.modules.realtime.api.internal.WebPushSubscriptionRepository"
    ) as MockRepo:
        inst = AsyncMock()
        inst.get_by_endpoint = AsyncMock(return_value=sub)
        inst.delete_by_id = AsyncMock(return_value=True)
        MockRepo.return_value = inst

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.request(
                "DELETE",
                "/api/internal/push/subscribe",
                json={"endpoint": "https://push/e"},
            )

    assert r.status_code == 204
    inst.delete_by_id.assert_awaited_once_with(sub.id, _USER_ID)
