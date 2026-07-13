"""Tests for analytics CSV export endpoints (EPIC-14, STORY-054, T10).

Test inventory
--------------
 1. test_route_export_registered          — GET /api/internal/analytics/export is registered.
 2. test_route_download_registered        — GET /api/internal/analytics/export/{key} registered.
 3. test_sync_export_returns_csv          — span ≤90 d: 200 text/csv + correct Content-Disposition.
 4. test_sync_export_csv_content          — CSV bytes contain KPI section header.
 5. test_sync_export_7d_range             — range=7d (7 days) takes sync path.
 6. test_sync_export_30d_range            — range=30d takes sync path.
 7. test_sync_export_90d_range            — range=90d (exactly 90) takes sync path.
 8. test_async_export_custom_long_range   — range=custom >90 d: 202 + task_id, task enqueued.
 9. test_async_payload_includes_ids       — .apply_async called with correct org/ws/user ids.
10. test_async_payload_includes_range     — .apply_async kwargs include range_, from_, to.
11. test_storage_key_workspace_prefixed   — worker saves key under workspace_id/ prefix.
12. test_no_attachment_rows_created       — DB session never calls add() (no attachment rows).
13. test_email_sent_with_link             — send_email called; html_body contains download URL.
14. test_local_fallback_url_in_email      — when public_url=None, email link points to /export/key.
15. test_s3_presign_url_in_email          — when public_url returns URL, email link is that URL.
16. test_download_endpoint_serves_csv     — GET /export/{key} streams CSV bytes.
17. test_download_endpoint_rejects_foreign_ws_key — key from another workspace → 403.
18. test_download_endpoint_rejects_non_analytics_key — key not under analytics-exports/ → 403.
19. test_download_endpoint_404_missing_key — storage.open raises FileNotFoundError → 404.
20. test_export_403_without_permission    — member role (no read:analytics:org) → 403.
21. test_export_401_without_auth          — unauthenticated → 401.
22. test_csv_render_kpis_present          — render_overview_csv output has all KPI rows.
23. test_csv_render_leads_by_source       — render_overview_csv has leads_by_source rows.
24. test_csv_render_deals_by_stage        — render_overview_csv has deals_by_stage rows.
25. test_csv_render_empty_sections        — empty lists → only header rows, no data rows.
"""

from __future__ import annotations

import asyncio
import csv
import datetime
import io
import uuid
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db, get_redis_dep
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.analytics.schemas import (
    AnalyticsActivityItem,
    AnalyticsOverviewOut,
    DealsByStageItem,
    KpisOut,
    KpiValue,
    LeadsBySourceItem,
    RevenueKpi,
    RevenueSeriesOut,
)
from app.modules.analytics.service import render_overview_csv
from app.modules.auth.models import User
from fastapi import FastAPI  # noqa: F401
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

# ---------------------------------------------------------------------------
# Shared UUIDs (UUIDv7 per project convention)
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_STAGE_ID = uuid.uuid7()
_ACTIVITY_ID = uuid.uuid7()
_ACTOR_ID = uuid.uuid7()

# A second workspace for cross-workspace security tests.
_OTHER_WS_ID = uuid.uuid7()


# ---------------------------------------------------------------------------
# Shared stub helpers
# ---------------------------------------------------------------------------


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


def _make_claims(
    roles: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
) -> AccessClaims:
    return AccessClaims(
        sub=str(user_id or _USER_ID),
        org_id=str(org_id or _ORG_ID),
        workspace_id=str(workspace_id or _WS_ID),
        roles=["admin"] if roles is None else roles,
        jti=str(uuid.uuid7()),
    )


def _make_overview(currency: str = "USD") -> AnalyticsOverviewOut:
    now = datetime.datetime(2026, 6, 23, 12, 0, tzinfo=datetime.UTC)
    return AnalyticsOverviewOut(
        currency=currency,
        kpis=KpisOut(
            revenue=RevenueKpi(current=10000.0, previous=8000.0, delta=2000.0, currency=currency),
            deals_closed=KpiValue(current=5.0, previous=3.0, delta=2.0),
            new_leads=KpiValue(current=20.0, previous=15.0, delta=5.0),
            conversion_rate=KpiValue(current=25.0, previous=20.0, delta=5.0),
        ),
        periodStart=datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC),
        periodEnd=datetime.datetime(2026, 7, 1, tzinfo=datetime.UTC),
        revenueSeries=RevenueSeriesOut(points=[], currency=currency),
        leadsBySource=[LeadsBySourceItem(source="Website", count=12)],
        dealsByStage=[DealsByStageItem(stage_id=_STAGE_ID, label="Proposal", count=3)],
        recentActivity=[
            AnalyticsActivityItem(
                id=_ACTIVITY_ID,
                workspace_id=_WS_ID,
                actor_user_id=_ACTOR_ID,
                parent_kind="deal",
                parent_id=uuid.uuid7(),
                kind="note",
                occurred_at=now,
                created_at=now,
            )
        ],
    )


async def _mock_get_db():
    session = AsyncMock()
    yield session


def _make_null_redis() -> AsyncMock:
    r = AsyncMock(spec=Redis)
    r.get = AsyncMock(return_value=None)
    r.setex = AsyncMock(return_value=True)
    return r


def _make_worker_session_factory(overview: AnalyticsOverviewOut):
    """Build a properly chained mock for worker_session_factory + AnalyticsService.

    The worker code does:
        async with worker_session_factory() as session:
            async with session.begin():
                await apply_session_rls(...)
                svc = AnalyticsService(session)
                overview = await svc.overview(...)

    We need the factory to act as an async context manager that yields a session
    object, and the session's begin() to return an async context manager too.
    Returns (mock_factory, mock_svc_instance) so callers can assert on them.
    """
    mock_session = AsyncMock()
    svc_inst = AsyncMock()
    svc_inst.overview = AsyncMock(return_value=overview)

    # session.begin() must return an async context manager (not a coroutine).
    @asynccontextmanager
    async def _begin():
        yield mock_session

    mock_session.begin = _begin

    # worker_session_factory() must return an async context manager.
    @asynccontextmanager
    async def _factory():
        yield mock_session

    return _factory, svc_inst


def _make_app(
    roles: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    redis_mock: AsyncMock | None = None,
) -> Any:
    app = create_app()
    user = _make_user()
    claims = _make_claims(
        roles=roles,
        workspace_id=workspace_id,
        org_id=org_id,
        user_id=user_id,
    )
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    if redis_mock is not None:
        app.dependency_overrides[get_redis_dep] = lambda: redis_mock
    else:
        app.dependency_overrides[get_redis_dep] = lambda: _make_null_redis()
    return app


# ===========================================================================
# 1 & 2: Route registration
# ===========================================================================


def test_route_export_registered() -> None:
    """GET /api/internal/analytics/export must be registered."""
    app = create_app()
    paths = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    assert ("/api/internal/analytics/export", frozenset({"GET"})) in paths, (
        "Route GET /api/internal/analytics/export is not registered"
    )


def test_route_download_registered() -> None:
    """GET /api/internal/analytics/export/{storage_key} must be registered."""
    app = create_app()
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/api/internal/analytics/export/{storage_key:path}" in paths, (
        "Route GET /api/internal/analytics/export/{storage_key:path} is not registered"
    )


# ===========================================================================
# 3. Sync export — ≤90d returns 200 text/csv
# ===========================================================================


@pytest.mark.asyncio
async def test_sync_export_returns_csv() -> None:
    """span ≤ 90 days: 200 response with Content-Type text/csv and attachment header."""
    overview = _make_overview()
    app = _make_app()

    with patch("app.modules.analytics.api.internal.AnalyticsService") as MockSvc:
        inst = AsyncMock()
        inst.overview = AsyncMock(return_value=overview)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.get("/api/internal/analytics/export", params={"range": "30d"})

    assert resp.status_code == 200
    assert "text/csv" in resp.headers["content-type"]
    cd = resp.headers.get("content-disposition", "")
    assert "attachment" in cd
    assert "analytics-30d.csv" in cd


# ===========================================================================
# 4. Sync export — CSV bytes contain KPI section header
# ===========================================================================


@pytest.mark.asyncio
async def test_sync_export_csv_content() -> None:
    """The CSV response body contains KPI section header and data rows."""
    overview = _make_overview()
    app = _make_app()

    with patch("app.modules.analytics.api.internal.AnalyticsService") as MockSvc:
        inst = AsyncMock()
        inst.overview = AsyncMock(return_value=overview)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.get("/api/internal/analytics/export", params={"range": "7d"})

    assert resp.status_code == 200
    body = resp.text
    # Must contain section header
    assert "section" in body
    assert "kpis" in body
    assert "revenue" in body
    assert "deals_closed" in body
    assert "new_leads" in body
    assert "conversion_rate" in body


# ===========================================================================
# 5–7: Sync path triggered for 7d, 30d, 90d
# ===========================================================================


@pytest.mark.parametrize("range_val", ["7d", "30d", "90d"])
@pytest.mark.asyncio
async def test_sync_ranges_return_200(range_val: str) -> None:
    """All preset ranges ≤ 90 days return 200 text/csv (not 202)."""
    overview = _make_overview()
    app = _make_app()

    with patch("app.modules.analytics.api.internal.AnalyticsService") as MockSvc:
        inst = AsyncMock()
        inst.overview = AsyncMock(return_value=overview)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.get("/api/internal/analytics/export", params={"range": range_val})

    assert resp.status_code == 200, f"Expected 200 for range={range_val}, got {resp.status_code}"
    assert "text/csv" in resp.headers["content-type"]


# ===========================================================================
# 8. Async export — custom range >90 days → 202 + task_id
# ===========================================================================


@pytest.mark.asyncio
async def test_async_export_custom_long_range() -> None:
    """range=custom with >90 d span: enqueues task and returns 202 with task_id."""
    app = _make_app()

    # A 120-day custom range.
    from_ = datetime.date(2026, 1, 1)
    to = datetime.date(2026, 5, 1)  # 120 days

    mock_result = MagicMock()
    mock_result.id = str(uuid.uuid7())

    with (
        patch("app.modules.analytics.api.internal.AnalyticsService"),
        patch("app.modules.analytics.api.internal.export_csv") as mock_task,
        patch("app.modules.analytics.api.internal.AuthService") as MockAuthSvc,
    ):
        auth_inst = AsyncMock()
        auth_inst.get_user_email = AsyncMock(return_value="test@example.com")
        MockAuthSvc.return_value = auth_inst

        mock_task.apply_async = MagicMock(return_value=mock_result)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.get(
                "/api/internal/analytics/export",
                params={
                    "range": "custom",
                    "from": from_.isoformat(),
                    "to": to.isoformat(),
                },
            )

    assert resp.status_code == 202
    data = resp.json()
    assert "task_id" in data
    assert data["status"] == "queued"


# ===========================================================================
# 9. Async payload includes org/workspace/user ids
# ===========================================================================


@pytest.mark.asyncio
async def test_async_payload_includes_ids() -> None:
    """apply_async is called with correct organization_id, workspace_id, user_id."""
    app = _make_app(
        org_id=_ORG_ID,
        workspace_id=_WS_ID,
        user_id=_USER_ID,
    )

    from_ = datetime.date(2025, 1, 1)
    to = datetime.date(2025, 6, 1)  # 151 days > 90

    mock_result = MagicMock()
    mock_result.id = str(uuid.uuid7())
    captured_kwargs: dict = {}

    def capture_apply_async(**kw: Any) -> MagicMock:
        captured_kwargs.update(kw.get("kwargs", {}))
        return mock_result

    with (
        patch("app.modules.analytics.api.internal.AnalyticsService"),
        patch("app.modules.analytics.api.internal.export_csv") as mock_task,
        patch("app.modules.analytics.api.internal.AuthService") as MockAuthSvc,
    ):
        auth_inst = AsyncMock()
        auth_inst.get_user_email = AsyncMock(return_value="user@example.com")
        MockAuthSvc.return_value = auth_inst
        mock_task.apply_async = MagicMock(side_effect=capture_apply_async)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            await c.get(
                "/api/internal/analytics/export",
                params={
                    "range": "custom",
                    "from": from_.isoformat(),
                    "to": to.isoformat(),
                },
            )

    assert captured_kwargs["organization_id"] == str(_ORG_ID)
    assert captured_kwargs["workspace_id"] == str(_WS_ID)
    assert captured_kwargs["user_id"] == str(_USER_ID)


# ===========================================================================
# 10. Async payload includes range params
# ===========================================================================


@pytest.mark.asyncio
async def test_async_payload_includes_range() -> None:
    """apply_async kwargs contain range_, from_, to."""
    app = _make_app()

    from_ = datetime.date(2025, 1, 1)
    to = datetime.date(2025, 6, 1)

    mock_result = MagicMock()
    mock_result.id = str(uuid.uuid7())
    captured: dict = {}

    def capture(**kw: Any) -> MagicMock:
        captured.update(kw.get("kwargs", {}))
        return mock_result

    with (
        patch("app.modules.analytics.api.internal.AnalyticsService"),
        patch("app.modules.analytics.api.internal.export_csv") as mock_task,
        patch("app.modules.analytics.api.internal.AuthService") as MockAuthSvc,
    ):
        auth_inst = AsyncMock()
        auth_inst.get_user_email = AsyncMock(return_value="user@example.com")
        MockAuthSvc.return_value = auth_inst
        mock_task.apply_async = MagicMock(side_effect=capture)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            await c.get(
                "/api/internal/analytics/export",
                params={
                    "range": "custom",
                    "from": from_.isoformat(),
                    "to": to.isoformat(),
                },
            )

    assert captured["range_"] == "custom"
    assert captured["from_"] == from_.isoformat()
    assert captured["to"] == to.isoformat()


# ===========================================================================
# 11. Worker saves storage key workspace-prefixed
# ===========================================================================


def test_storage_key_workspace_prefixed() -> None:
    """The Celery task saves artifacts under {workspace_id}/ prefix."""
    ws_id = str(uuid.uuid7())
    overview = _make_overview()
    saved_keys: list[str] = []

    def fake_save(workspace_id: str, key_hint: str, data: bytes, ct: str) -> str:
        key = f"{workspace_id}/{key_hint.lstrip('/')}"
        saved_keys.append(key)
        return key

    mock_storage = MagicMock()
    mock_storage.save.side_effect = fake_save
    mock_storage.public_url.return_value = None  # local fallback

    factory, svc_inst = _make_worker_session_factory(overview)

    with (
        patch("app.workers.tasks.analytics.worker_session_factory", factory),
        patch("app.workers.tasks.analytics.get_storage", return_value=mock_storage),
        patch("app.workers.tasks.analytics.send_email"),
        patch("app.workers.tasks.analytics.get_settings"),
        patch("app.workers.tasks.analytics.AnalyticsService", return_value=svc_inst),
        patch("app.workers.tasks.analytics.apply_session_rls"),
    ):
        from app.workers.tasks.analytics import _export_csv_async

        asyncio.run(
            _export_csv_async(
                organization_id=str(uuid.uuid7()),
                workspace_id=ws_id,
                user_id=str(uuid.uuid7()),
                range_="30d",
                from_=None,
                to=None,
                user_email="test@example.com",
                base_url="http://test",
                task=MagicMock(retry=MagicMock(side_effect=Exception("retry"))),
            )
        )

    assert len(saved_keys) == 1
    assert saved_keys[0].startswith(f"{ws_id}/"), (
        f"Storage key {saved_keys[0]!r} not prefixed with workspace_id {ws_id!r}"
    )


# ===========================================================================
# 12. No attachment rows created
# ===========================================================================


@pytest.mark.asyncio
async def test_no_attachment_rows_created() -> None:
    """The sync export path never calls session.add() (no DB rows created)."""
    overview = _make_overview()
    captured_session: list[AsyncMock] = []

    async def _capturing_db():
        session = AsyncMock()
        captured_session.append(session)
        yield session

    app = create_app()
    user = _make_user()
    claims = _make_claims()
    app.dependency_overrides[get_db] = _capturing_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    app.dependency_overrides[get_redis_dep] = lambda: _make_null_redis()

    with patch("app.modules.analytics.api.internal.AnalyticsService") as MockSvc:
        inst = AsyncMock()
        inst.overview = AsyncMock(return_value=overview)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.get("/api/internal/analytics/export", params={"range": "7d"})

    assert resp.status_code == 200
    # Session.add must never be called (no attachment rows).
    for session in captured_session:
        session.add.assert_not_called()


# ===========================================================================
# 13. Email sent with download link (worker)
# ===========================================================================


def test_email_sent_with_link() -> None:
    """The worker calls send_email with a body containing the download URL."""
    overview = _make_overview()
    sent_emails: list[dict] = []
    ws_id = str(uuid.uuid7())

    def fake_save(workspace_id: str, key_hint: str, data: bytes, ct: str) -> str:
        # Mirrors real LocalStorage.save: flat key_hint, no sub-directory segment.
        # key_hint = "analytics-export-30d.csv" → key = "{ws}/{uuid}-analytics-export-30d.csv"
        return f"{workspace_id}/{uuid.uuid7()}-{key_hint}"

    mock_storage = MagicMock()
    mock_storage.save.side_effect = fake_save
    mock_storage.public_url.return_value = "https://s3.example.com/presigned?token=abc"

    def capture_send(settings: Any, *, to: str, subject: str, html_body: str, **kw: Any) -> None:
        sent_emails.append({"to": to, "html_body": html_body})

    factory, svc_inst = _make_worker_session_factory(overview)

    with (
        patch("app.workers.tasks.analytics.worker_session_factory", factory),
        patch("app.workers.tasks.analytics.get_storage", return_value=mock_storage),
        patch("app.workers.tasks.analytics.send_email", side_effect=capture_send),
        patch("app.workers.tasks.analytics.get_settings"),
        patch("app.workers.tasks.analytics.AnalyticsService", return_value=svc_inst),
        patch("app.workers.tasks.analytics.apply_session_rls"),
    ):
        from app.workers.tasks.analytics import _export_csv_async

        asyncio.run(
            _export_csv_async(
                organization_id=str(uuid.uuid7()),
                workspace_id=ws_id,
                user_id=str(uuid.uuid7()),
                range_="30d",
                from_=None,
                to=None,
                user_email="recipient@example.com",
                base_url="http://test",
                task=MagicMock(retry=MagicMock(side_effect=Exception("retry"))),
            )
        )

    assert len(sent_emails) == 1
    assert sent_emails[0]["to"] == "recipient@example.com"
    assert "https://s3.example.com/presigned?token=abc" in sent_emails[0]["html_body"]


# ===========================================================================
# 14. Local fallback: email link points at /api/internal/analytics/export/{key}
# ===========================================================================


def test_local_fallback_url_in_email() -> None:
    """When storage.public_url() returns None, the emailed link is the API download endpoint."""
    overview = _make_overview()
    ws_id = str(uuid.uuid7())
    sent_emails: list[dict] = []

    def fake_save(workspace_id: str, key_hint: str, data: bytes, ct: str) -> str:
        # Mirrors real LocalStorage.save: flat key_hint, no sub-directory segment.
        # key_hint = "analytics-export-7d.csv" → key = "{ws}/{uuid}-analytics-export-7d.csv"
        return f"{workspace_id}/{uuid.uuid7()}-{key_hint}"

    mock_storage = MagicMock()
    mock_storage.save.side_effect = fake_save
    # Simulate local backend: public_url returns None.
    mock_storage.public_url.return_value = None

    def capture_send(settings: Any, *, to: str, subject: str, html_body: str, **kw: Any) -> None:
        sent_emails.append({"html_body": html_body})

    factory, svc_inst = _make_worker_session_factory(overview)

    with (
        patch("app.workers.tasks.analytics.worker_session_factory", factory),
        patch("app.workers.tasks.analytics.get_storage", return_value=mock_storage),
        patch("app.workers.tasks.analytics.send_email", side_effect=capture_send),
        patch("app.workers.tasks.analytics.get_settings"),
        patch("app.workers.tasks.analytics.AnalyticsService", return_value=svc_inst),
        patch("app.workers.tasks.analytics.apply_session_rls"),
    ):
        from app.workers.tasks.analytics import _export_csv_async

        asyncio.run(
            _export_csv_async(
                organization_id=str(uuid.uuid7()),
                workspace_id=ws_id,
                user_id=str(uuid.uuid7()),
                range_="7d",
                from_=None,
                to=None,
                user_email="local@example.com",
                base_url="http://api.test",
                task=MagicMock(retry=MagicMock(side_effect=Exception("retry"))),
            )
        )

    assert len(sent_emails) == 1
    html = sent_emails[0]["html_body"]
    # The link must point to the authenticated download endpoint.
    # Real key shape: {ws_id}/{uuid}-analytics-export-7d.csv  (no sub-directory)
    # URL: http://api.test/api/internal/analytics/export/{storage_key}
    expected_base = f"http://api.test/api/internal/analytics/export/{ws_id}/"
    assert expected_base in html, (
        f"Expected local-fallback URL prefix {expected_base!r} in email body: {html!r}"
    )
    # The filename portion must contain the analytics-export token.
    assert "analytics-export" in html, (
        f"Expected 'analytics-export' token in local-fallback URL in email body: {html!r}"
    )


# ===========================================================================
# 15. S3 presign URL in email
# ===========================================================================


def test_s3_presign_url_in_email() -> None:
    """When public_url() returns a URL, that presigned URL is embedded in the email."""
    overview = _make_overview()
    ws_id = str(uuid.uuid7())
    presign_url = "https://bucket.s3.amazonaws.com/key?X-Amz-Signature=abc123"
    sent_emails: list[dict] = []

    def fake_save(workspace_id: str, key_hint: str, data: bytes, ct: str) -> str:
        # Mirrors real LocalStorage.save: flat key_hint, no sub-directory segment.
        return f"{workspace_id}/{uuid.uuid7()}-{key_hint}"

    mock_storage = MagicMock()
    mock_storage.save.side_effect = fake_save
    mock_storage.public_url.return_value = presign_url

    def capture_send(settings: Any, *, to: str, subject: str, html_body: str, **kw: Any) -> None:
        sent_emails.append({"html_body": html_body})

    factory, svc_inst = _make_worker_session_factory(overview)

    with (
        patch("app.workers.tasks.analytics.worker_session_factory", factory),
        patch("app.workers.tasks.analytics.get_storage", return_value=mock_storage),
        patch("app.workers.tasks.analytics.send_email", side_effect=capture_send),
        patch("app.workers.tasks.analytics.get_settings"),
        patch("app.workers.tasks.analytics.AnalyticsService", return_value=svc_inst),
        patch("app.workers.tasks.analytics.apply_session_rls"),
    ):
        from app.workers.tasks.analytics import _export_csv_async

        asyncio.run(
            _export_csv_async(
                organization_id=str(uuid.uuid7()),
                workspace_id=ws_id,
                user_id=str(uuid.uuid7()),
                range_="90d",
                from_=None,
                to=None,
                user_email="s3user@example.com",
                base_url="http://api.test",
                task=MagicMock(retry=MagicMock(side_effect=Exception("retry"))),
            )
        )

    assert presign_url in sent_emails[0]["html_body"]


# ===========================================================================
# 16. Download endpoint streams CSV bytes
# ===========================================================================


@pytest.mark.asyncio
async def test_download_endpoint_serves_csv() -> None:
    """GET /export/{key} streams the stored CSV when the key belongs to the workspace.

    Key shape: {ws_id}/{uuid}-analytics-export-{range}.csv  (flat, no sub-directory).
    The download endpoint guards on workspace prefix AND filename token "analytics-export".
    """
    csv_content = b"section,metric,current\nkpis,revenue,100\n"
    # Real key shape produced by LocalStorage.save with key_hint="analytics-export-7d.csv"
    storage_key = f"{_WS_ID}/{uuid.uuid7()}-analytics-export-7d.csv"

    app = _make_app()

    mock_storage = MagicMock()
    mock_storage.open.return_value = csv_content

    with patch("app.modules.analytics.api.internal.get_storage", return_value=mock_storage):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.get(f"/api/internal/analytics/export/{storage_key}")

    assert resp.status_code == 200
    assert "text/csv" in resp.headers["content-type"]
    assert resp.content == csv_content
    mock_storage.open.assert_called_once_with(storage_key)


# ===========================================================================
# 17. Download endpoint rejects foreign workspace key
# ===========================================================================


@pytest.mark.asyncio
async def test_download_endpoint_rejects_foreign_ws_key() -> None:
    """GET /export/{other_ws_key} returns 403 when key belongs to a different workspace.

    Even though the key has the correct analytics-export token in the filename,
    the workspace prefix guard (Guard 1) must reject it.
    """
    # The app's workspace is _WS_ID; the key belongs to _OTHER_WS_ID.
    foreign_key = f"{_OTHER_WS_ID}/{uuid.uuid7()}-analytics-export-7d.csv"
    app = _make_app(workspace_id=_WS_ID)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get(f"/api/internal/analytics/export/{foreign_key}")

    assert resp.status_code == 403


# ===========================================================================
# 18. Download endpoint rejects non-analytics-exports key
# ===========================================================================


@pytest.mark.asyncio
async def test_download_endpoint_rejects_non_analytics_key() -> None:
    """GET /export/{key_without_analytics-export_token} returns 403.

    Guard 2 (artifact-type): the filename portion must contain "analytics-export".
    A workspace-scoped attachment key (no such token) must be rejected.
    """
    # Workspace-prefixed but lacks the "analytics-export" filename token.
    attachment_key = f"{_WS_ID}/{uuid.uuid7()}-some-attachment.pdf"
    app = _make_app(workspace_id=_WS_ID)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get(f"/api/internal/analytics/export/{attachment_key}")

    assert resp.status_code == 403


# ===========================================================================
# 19. Download endpoint returns 404 for missing artifact
# ===========================================================================


@pytest.mark.asyncio
async def test_download_endpoint_404_missing_key() -> None:
    """GET /export/{key} returns 404 when storage.open raises FileNotFoundError."""
    # Use real key shape so both guards pass before storage.open is called.
    storage_key = f"{_WS_ID}/{uuid.uuid7()}-analytics-export-30d.csv"
    app = _make_app(workspace_id=_WS_ID)

    mock_storage = MagicMock()
    mock_storage.open.side_effect = FileNotFoundError("not found")

    with patch("app.modules.analytics.api.internal.get_storage", return_value=mock_storage):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.get(f"/api/internal/analytics/export/{storage_key}")

    assert resp.status_code == 404


# ===========================================================================
# 20 & 21: RBAC and auth guards
# ===========================================================================


@pytest.mark.asyncio
async def test_export_403_without_permission() -> None:
    """member role (no read:analytics:org) gets 403 on /export."""
    app = _make_app(roles=["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/api/internal/analytics/export", params={"range": "30d"})

    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_export_401_without_auth() -> None:
    """Unauthenticated request to /export gets 401."""
    app = create_app()

    async def _bare_db():
        yield AsyncMock()

    app.dependency_overrides[get_db] = _bare_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/api/internal/analytics/export", params={"range": "30d"})

    assert resp.status_code == 401


# ===========================================================================
# 22–25: Unit tests for render_overview_csv
# ===========================================================================


def _make_overview_for_csv() -> AnalyticsOverviewOut:
    """Minimal overview with known values for CSV assertion."""
    now = datetime.datetime(2026, 6, 23, 12, 0, tzinfo=datetime.UTC)
    return AnalyticsOverviewOut(
        currency="EUR",
        kpis=KpisOut(
            revenue=RevenueKpi(current=5000.0, previous=4000.0, delta=1000.0, currency="EUR"),
            deals_closed=KpiValue(current=10.0, previous=7.0, delta=3.0),
            new_leads=KpiValue(current=30.0, previous=20.0, delta=10.0),
            conversion_rate=KpiValue(current=33.3, previous=35.0, delta=-1.7),
        ),
        periodStart=datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC),
        periodEnd=datetime.datetime(2026, 7, 1, tzinfo=datetime.UTC),
        revenueSeries=RevenueSeriesOut(points=[], currency="EUR"),
        leadsBySource=[
            LeadsBySourceItem(source="Referral", count=8),
            LeadsBySourceItem(source="Unknown", count=4),
        ],
        dealsByStage=[
            DealsByStageItem(stage_id=_STAGE_ID, label="Discovery", count=5),
        ],
        recentActivity=[
            AnalyticsActivityItem(
                id=_ACTIVITY_ID,
                workspace_id=_WS_ID,
                actor_user_id=_ACTOR_ID,
                parent_kind="lead",
                parent_id=uuid.uuid7(),
                kind="note",
                occurred_at=now,
                created_at=now,
            )
        ],
    )


def _parse_csv(data: bytes) -> list[list[str]]:
    """Parse CSV bytes into a list of rows (each row is a list of strings)."""
    text = data.decode("utf-8")
    reader = csv.reader(io.StringIO(text))
    return list(reader)


def test_csv_render_kpis_present() -> None:
    """render_overview_csv output contains all four KPI rows."""
    overview = _make_overview_for_csv()
    data = render_overview_csv(overview)
    rows = _parse_csv(data)

    # Extract the "section" column values for rows where section == "kpis"
    kpi_rows = [r for r in rows if r and r[0] == "kpis"]
    metric_names = {r[1] for r in kpi_rows}

    assert "revenue" in metric_names, f"Missing 'revenue' KPI row; metrics found: {metric_names}"
    assert "deals_closed" in metric_names
    assert "new_leads" in metric_names
    assert "conversion_rate_pct" in metric_names

    # Verify revenue value
    rev_row = next(r for r in kpi_rows if r[1] == "revenue")
    assert float(rev_row[2]) == 5000.0
    assert float(rev_row[3]) == 4000.0
    assert float(rev_row[4]) == 1000.0
    assert rev_row[5] == "EUR"


def test_csv_render_leads_by_source() -> None:
    """render_overview_csv contains leads_by_source rows."""
    overview = _make_overview_for_csv()
    data = render_overview_csv(overview)
    rows = _parse_csv(data)

    leads_rows = [r for r in rows if r and r[0] == "leads_by_source"]
    sources = {r[1]: int(r[2]) for r in leads_rows}

    assert sources.get("Referral") == 8
    assert sources.get("Unknown") == 4


def test_csv_render_deals_by_stage() -> None:
    """render_overview_csv contains deals_by_stage rows with stage_id and label."""
    overview = _make_overview_for_csv()
    data = render_overview_csv(overview)
    rows = _parse_csv(data)

    stage_rows = [r for r in rows if r and r[0] == "deals_by_stage"]
    assert len(stage_rows) == 1

    row = stage_rows[0]
    # row: [section, stage_id, label, count, "", currency]
    assert row[1] == str(_STAGE_ID)
    assert row[2] == "Discovery"
    assert int(row[3]) == 5
    # Currency is in the last populated column
    assert "EUR" in row


def test_csv_render_empty_sections() -> None:
    """Empty leadsBySource and dealsByStage produce only header rows (no data rows)."""
    overview = AnalyticsOverviewOut(
        currency="USD",
        kpis=KpisOut(
            revenue=RevenueKpi(current=0.0, previous=0.0, delta=0.0, currency="USD"),
            deals_closed=KpiValue(current=0.0, previous=0.0, delta=0.0),
            new_leads=KpiValue(current=0.0, previous=0.0, delta=0.0),
            conversion_rate=KpiValue(current=0.0, previous=0.0, delta=0.0),
        ),
        periodStart=datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC),
        periodEnd=datetime.datetime(2026, 7, 1, tzinfo=datetime.UTC),
        revenueSeries=RevenueSeriesOut(points=[], currency="USD"),
        leadsBySource=[],
        dealsByStage=[],
        recentActivity=[],
    )

    data = render_overview_csv(overview)
    rows = _parse_csv(data)

    leads_rows = [r for r in rows if r and r[0] == "leads_by_source"]
    stage_rows = [r for r in rows if r and r[0] == "deals_by_stage"]

    assert leads_rows == [], f"Expected no leads_by_source data rows, got: {leads_rows}"
    assert stage_rows == [], f"Expected no deals_by_stage data rows, got: {stage_rows}"

    # KPI rows should still be present.
    kpi_rows = [r for r in rows if r and r[0] == "kpis"]
    assert len(kpi_rows) == 4


# ===========================================================================
# 26. REAL round-trip test: LocalStorage.save → download endpoint
# ===========================================================================
#
# This test calls the REAL LocalStorage.save (not a mock) with the worker's
# actual key_hint, takes the RETURNED storage_key, and hits the download
# endpoint with it.  It will FAIL if the prefix guard and real key shape
# disagree — e.g. if someone reintroduces a slash in key_hint that gets
# flattened by _safe_filename, causing the download guard to reject the key.
#
# Two assertions:
# (a) Owning workspace gets 200 + CSV bytes.
# (b) Different workspace gets 403 (cross-workspace isolation guard).
# ===========================================================================


@pytest.mark.asyncio
async def test_local_storage_save_download_roundtrip() -> None:
    """Real LocalStorage.save() → download endpoint round-trip.

    Calls the actual LocalStorage.save() with the worker's key_hint so we
    test the REAL key shape the storage layer produces, then hits the download
    endpoint and asserts:
    - 200 + original CSV bytes for the owning workspace.
    - 403 when a different workspace attempts to download that key.

    This test FAILS if key_hint has a slash that _safe_filename flattens,
    because the real key would then not satisfy the download guard.
    """
    import tempfile

    from app.modules.attachment.storage import LocalStorage

    # Use a temp directory so the test is hermetic and doesn't pollute the
    # configured storage root (or fail if it doesn't exist).
    with tempfile.TemporaryDirectory() as tmpdir:
        storage = LocalStorage(tmpdir)

        ws_id = uuid.uuid7()
        csv_bytes = b"section,metric,current\nkpis,revenue,42\n"

        # This is the EXACT key_hint the worker uses (see analytics.py).
        key_hint = "analytics-export-30d.csv"

        # Call the real save — returns the real storage_key.
        real_key = storage.save(
            str(ws_id),
            key_hint,
            csv_bytes,
            "text/csv",
        )

        # Sanity: real_key must be workspace-prefixed.
        assert real_key.startswith(f"{ws_id}/"), (
            f"Real storage key {real_key!r} is not prefixed with workspace_id {ws_id!r}. "
            f"The worker's workspace-prefix safety assertion would also catch this."
        )

        # Sanity: real_key filename must contain the analytics-export token.
        filename_part = real_key.rsplit("/", 1)[-1]
        assert "analytics-export" in filename_part, (
            f"Real storage key filename {filename_part!r} does not contain 'analytics-export'. "
            f"The download guard will reject this key. Check key_hint and _safe_filename behavior."
        )

        # ------------------------------------------------------------------
        # (a) Owning workspace: 200 + CSV bytes
        # ------------------------------------------------------------------
        app = _make_app(workspace_id=ws_id)
        with patch("app.modules.analytics.api.internal.get_storage", return_value=storage):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
                resp = await c.get(f"/api/internal/analytics/export/{real_key}")

        assert resp.status_code == 200, (
            f"Expected 200 for owning workspace download, got {resp.status_code}. "
            f"real_key={real_key!r}. "
            f"If this is 403 the download guard is rejecting a key it should accept — "
            f"the key shape from storage.save() and the guard are misaligned."
        )
        assert resp.content == csv_bytes, (
            f"Downloaded bytes differ from saved bytes. "
            f"Expected {csv_bytes!r}, got {resp.content!r}."
        )
        assert "text/csv" in resp.headers["content-type"]

        # ------------------------------------------------------------------
        # (b) Different workspace: 403 (cross-workspace isolation)
        # ------------------------------------------------------------------
        other_ws_id = uuid.uuid7()
        app_other = _make_app(workspace_id=other_ws_id)
        with patch("app.modules.analytics.api.internal.get_storage", return_value=storage):
            async with AsyncClient(
                transport=ASGITransport(app=app_other), base_url="http://test"
            ) as c:
                resp_other = await c.get(f"/api/internal/analytics/export/{real_key}")

        assert resp_other.status_code == 403, (
            f"Expected 403 when a different workspace tries to download key {real_key!r}, "
            f"got {resp_other.status_code}. Cross-workspace isolation guard is broken."
        )
