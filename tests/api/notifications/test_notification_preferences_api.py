"""STORY-045 T5: /notification-preferences API.

Uses the REAL NotificationPreferenceService so the SMS/push guards fire through
HTTP; persistence (repo + audit) and AuthService.get_sms_opt_in are mocked, so no
DB is needed. Cross-user scoping is asserted via the id the endpoint passes down.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.notification.event_kinds import EVENT_KINDS
from httpx import ASGITransport, AsyncClient

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()


def _make_user(user_id: uuid.UUID | None = None) -> User:
    u = MagicMock(spec=User)
    u.id = user_id or _USER_ID
    u.status = "active"
    return u


def _make_claims(user_id: uuid.UUID | None = None) -> AccessClaims:
    uid = user_id or _USER_ID
    return AccessClaims(
        sub=str(uid),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=["member"],
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _app(user_id: uuid.UUID | None = None):
    app = create_app()
    user = _make_user(user_id)
    claims = _make_claims(user_id)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


def _pref_row(event_kind: str, **over) -> SimpleNamespace:
    base = dict(
        in_app=True, email=True, sms=False, push=False,
        quiet_hours_start=None, quiet_hours_end=None, timezone="UTC",
    )
    base.update(over)
    return SimpleNamespace(event_kind=event_kind, **base)


@contextmanager
def _patched(*, sms_opt_in: bool, list_for_user=None, upsert_row=None):
    """Patch AuthService (sms flag) + the service's repo/audit; yield the repo mock."""
    repo = MagicMock()
    repo.list_for_user = AsyncMock(return_value=list_for_user or [])
    repo.get = AsyncMock(return_value=None)
    repo.upsert = AsyncMock(return_value=upsert_row)
    auth_inst = MagicMock()
    auth_inst.get_sms_opt_in = AsyncMock(return_value=sms_opt_in)
    with (
        patch("app.modules.notification.api.internal.AuthService", return_value=auth_inst),
        patch(
            "app.modules.notification.service.NotificationPreferenceRepository",
            return_value=repo,
        ),
        patch("app.modules.notification.service.AuditLogService", return_value=AsyncMock()),
    ):
        yield repo


# ── Auth ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_preferences_no_auth_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/internal/notification-preferences")
    assert resp.status_code == 401


# ── GET matrix ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_matrix_returns_all_kinds_and_flag() -> None:
    app = _app()
    with _patched(sms_opt_in=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/internal/notification-preferences")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == len(EVENT_KINDS)
    assert body["sms_opt_in"] is True


# ── PATCH ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_patch_email_false_persists() -> None:
    app = _app()
    with _patched(sms_opt_in=False, upsert_row=_pref_row("task.assigned", email=False)) as repo:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.patch(
                "/api/internal/notification-preferences/task.assigned", json={"email": False}
            )
    assert resp.status_code == 200
    assert resp.json()["email"] is False
    repo.upsert.assert_awaited_once()


@pytest.mark.asyncio
async def test_patch_unknown_kind_404() -> None:
    app = _app()
    with _patched(sms_opt_in=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.patch(
                "/api/internal/notification-preferences/nope.bad", json={"email": False}
            )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_patch_sms_without_opt_in_409() -> None:
    """Spec scenario 1 through HTTP: sms=true while opt-in is false → 409."""
    app = _app()
    with _patched(sms_opt_in=False):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.patch(
                "/api/internal/notification-preferences/task.assigned", json={"sms": True}
            )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "E_SMS_OPT_IN_REQUIRED"


@pytest.mark.asyncio
async def test_patch_push_rejected_422() -> None:
    """When VAPID is unconfigured, enabling push is rejected (STORY-070)."""
    app = _app()
    with (
        _patched(sms_opt_in=True),
        patch(
            "app.modules.notification.service.get_settings",
            return_value=SimpleNamespace(push_enabled=False),
        ),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.patch(
                "/api/internal/notification-preferences/task.assigned", json={"push": True}
            )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "E_PUSH_UNAVAILABLE"


@pytest.mark.asyncio
async def test_cross_user_scoping() -> None:
    """The endpoint scopes to the authenticated user's id (RLS boundary)."""
    user_b = uuid.uuid7()
    app = _app(user_id=user_b)
    with _patched(sms_opt_in=False) as repo:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/internal/notification-preferences")
    assert resp.status_code == 200
    repo.list_for_user.assert_awaited_once_with(user_b)
