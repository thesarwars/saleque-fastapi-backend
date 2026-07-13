"""Tests for GET /api/internal/analytics/overview (EPIC-14, STORY-054, T9).

Test inventory
--------------
 1. test_route_exists_in_app              — path /api/internal/analytics/overview
                                            is registered with GET method.
 2. test_overview_returns_200_with_shape  — contract: 200 + AnalyticsOverviewOut shape.
 3. test_overview_403_without_permission  — role without read:analytics:org gets 403.
 4. test_overview_401_without_auth        — unauthenticated request gets 401.
 5. test_empty_data_returns_zeros_200     — empty workspace → all-zero payload, HTTP 200
                                            (must not 422).
 6. test_cache_miss_then_hit              — first call computes (service called), second
                                            served from cache (service NOT called again).
 7. test_cache_key_ttl                    — Redis key is set with TTL ≈ 300 s.
 8. test_tenancy_separate_cache_keys      — two workspaces never share a cached payload
                                            (distinct keys, distinct responses).
"""

from __future__ import annotations

import datetime
import json
import uuid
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
_ACTOR_ID = uuid.uuid7()
_ACTIVITY_ID = uuid.uuid7()


# ---------------------------------------------------------------------------
# Stub helpers
# ---------------------------------------------------------------------------


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


def _make_claims(
    roles: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
) -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(workspace_id or _WS_ID),
        roles=["admin"] if roles is None else roles,
        jti=str(uuid.uuid7()),
    )


def _make_overview_out(currency: str = "USD") -> AnalyticsOverviewOut:
    """Return a minimal but valid AnalyticsOverviewOut."""
    now = datetime.datetime(2026, 6, 23, 12, 0, tzinfo=datetime.UTC)
    return AnalyticsOverviewOut(
        currency=currency,
        kpis=KpisOut(
            revenue=RevenueKpi(current=100.0, previous=80.0, delta=20.0, currency=currency),
            deals_closed=KpiValue(current=5.0, previous=3.0, delta=2.0),
            new_leads=KpiValue(current=20.0, previous=15.0, delta=5.0),
            conversion_rate=KpiValue(current=20.0, previous=20.0, delta=0.0),
        ),
        periodStart=datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC),
        periodEnd=datetime.datetime(2026, 7, 1, tzinfo=datetime.UTC),
        revenueSeries=RevenueSeriesOut(points=[], currency=currency),
        leadsBySource=[LeadsBySourceItem(source="Website", count=10)],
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


def _zero_overview_out() -> AnalyticsOverviewOut:
    """Return an all-zero AnalyticsOverviewOut (empty workspace scenario)."""
    return AnalyticsOverviewOut(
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


async def _mock_get_db():
    session = AsyncMock()
    yield session


def _make_null_redis() -> AsyncMock:
    """Return a Redis mock that always reports a cache miss (get → None)."""
    r = AsyncMock(spec=Redis)
    r.get = AsyncMock(return_value=None)
    r.setex = AsyncMock(return_value=True)
    return r


def _make_app(
    roles: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
    redis_mock: AsyncMock | None = None,
) -> Any:
    """Build a test FastAPI app with auth + DB + Redis overridden."""
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles=roles, workspace_id=workspace_id)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    if redis_mock is not None:
        app.dependency_overrides[get_redis_dep] = lambda: redis_mock
    return app


# ---------------------------------------------------------------------------
# 1. Route registration
# ---------------------------------------------------------------------------


def test_route_exists_in_app() -> None:
    """The path /api/internal/analytics/overview must be registered with GET."""
    app = create_app()
    paths = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    assert ("/api/internal/analytics/overview", frozenset({"GET"})) in paths, (
        "Route GET /api/internal/analytics/overview is not registered"
    )


# ---------------------------------------------------------------------------
# 2. Contract: 200 + expected payload shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overview_returns_200_with_shape() -> None:
    """GET /api/internal/analytics/overview returns 200 with AnalyticsOverviewOut shape."""
    overview = _make_overview_out()
    redis_mock = _make_null_redis()

    app = _make_app(roles=["admin"], redis_mock=redis_mock)

    with patch("app.modules.analytics.api.internal.AnalyticsService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.overview = AsyncMock(return_value=overview)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/analytics/overview",
                params={"range": "30d"},
            )

    assert response.status_code == 200
    data = response.json()

    # Top-level keys
    expected_keys = (
        "currency",
        "kpis",
        "revenueSeries",
        "leadsBySource",
        "dealsByStage",
        "recentActivity",
    )
    for key in expected_keys:
        assert key in data, f"Missing top-level key: {key!r}"

    # KPI subkeys
    for kpi_key in ("revenue", "deals_closed", "new_leads", "conversion_rate"):
        assert kpi_key in data["kpis"], f"Missing kpis.{kpi_key}"

    # Revenue KPI has currency
    assert "currency" in data["kpis"]["revenue"]

    # revenueSeries has points
    assert "points" in data["revenueSeries"]


# ---------------------------------------------------------------------------
# 3. RBAC: 403 when caller lacks read:analytics:org
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overview_403_without_permission() -> None:
    """Roles without read:analytics:org must receive HTTP 403."""
    redis_mock = _make_null_redis()
    app = _make_app(roles=["member"], redis_mock=redis_mock)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/internal/analytics/overview",
            params={"range": "30d"},
        )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 4. Auth guard: 401 without token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overview_401_without_auth() -> None:
    """Unauthenticated request (no auth dep override) must get 401."""
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    # No auth override → real guard fires → 401

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/internal/analytics/overview",
            params={"range": "30d"},
        )

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# 5. Empty data → zeros payload, HTTP 200 (not 422)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_data_returns_zeros_200() -> None:
    """New workspace with no data must return all-zero payload with HTTP 200."""
    zero_out = _zero_overview_out()
    redis_mock = _make_null_redis()
    app = _make_app(roles=["admin"], redis_mock=redis_mock)

    with patch("app.modules.analytics.api.internal.AnalyticsService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.overview = AsyncMock(return_value=zero_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/analytics/overview",
                params={"range": "7d"},
            )

    assert response.status_code == 200
    data = response.json()
    assert data["kpis"]["revenue"]["current"] == pytest.approx(0.0)
    assert data["kpis"]["deals_closed"]["current"] == pytest.approx(0.0)
    assert data["kpis"]["new_leads"]["current"] == pytest.approx(0.0)
    assert data["kpis"]["conversion_rate"]["current"] == pytest.approx(0.0)
    assert data["leadsBySource"] == []
    assert data["dealsByStage"] == []
    assert data["recentActivity"] == []


# ---------------------------------------------------------------------------
# 6. Cache miss → service called; cache hit → service NOT called again
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cache_miss_then_hit() -> None:
    """First call: cache miss, service.overview called.
    Second call: cache hit, service.overview NOT called again."""
    overview = _make_overview_out()
    serialised = json.dumps(overview.model_dump(mode="json"))

    # Simulate: first get() → None (miss), second get() → serialised (hit)
    redis_mock = AsyncMock(spec=Redis)
    redis_mock.get = AsyncMock(side_effect=[None, serialised])
    redis_mock.setex = AsyncMock(return_value=True)

    app = _make_app(roles=["admin"], redis_mock=redis_mock)

    with patch("app.modules.analytics.api.internal.AnalyticsService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.overview = AsyncMock(return_value=overview)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # First call → cache miss → service called
            resp1 = await client.get(
                "/api/internal/analytics/overview",
                params={"range": "30d"},
            )
            # Second call → cache hit → service NOT called again
            resp2 = await client.get(
                "/api/internal/analytics/overview",
                params={"range": "30d"},
            )

    assert resp1.status_code == 200
    assert resp2.status_code == 200

    # Service was constructed (and overview called) exactly once.
    assert svc_instance.overview.await_count == 1, (
        f"Expected overview() called once (cache hit on 2nd), "
        f"but was called {svc_instance.overview.await_count} times"
    )

    # setex was called once (on the miss).
    redis_mock.setex.assert_awaited_once()


# ---------------------------------------------------------------------------
# 7. Cache key TTL ≈ 300 s
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cache_key_ttl() -> None:
    """Redis setex must be called with TTL = 300 and the expected key format."""
    overview = _make_overview_out()
    redis_mock = _make_null_redis()
    app = _make_app(roles=["admin"], redis_mock=redis_mock)

    with patch("app.modules.analytics.api.internal.AnalyticsService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.overview = AsyncMock(return_value=overview)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.get(
                "/api/internal/analytics/overview",
                params={"range": "7d"},
            )

    redis_mock.setex.assert_awaited_once()
    call_args = redis_mock.setex.call_args
    key_arg: str = call_args[0][0]
    ttl_arg: int = call_args[0][1]

    assert ttl_arg == 300, f"Expected TTL=300, got {ttl_arg}"
    # Key must be workspace-scoped and contain the range.
    assert str(_WS_ID) in key_arg, "Cache key must include workspace_id"
    assert "7d" in key_arg, "Cache key must include the range value"
    assert key_arg.startswith("analytics:overview:"), (
        "Cache key must start with 'analytics:overview:'"
    )


# ---------------------------------------------------------------------------
# 8. Tenancy: two workspaces never share a cached payload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tenancy_separate_cache_keys() -> None:
    """Two workspaces must produce distinct cache keys and never share a payload.

    This is the critical regression guard for R-08 (tenant isolation).
    We exercise the endpoint with two different workspace_id values and assert:
    - The Redis setex was called with two distinct keys.
    - The two keys differ by workspace_id segment.
    - Neither workspace receives the other's cached payload.
    """
    ws_a = uuid.uuid7()
    ws_b = uuid.uuid7()

    overview_a = _make_overview_out(currency="USD")
    overview_b = _make_overview_out(currency="EUR")

    captured_keys: list[str] = []

    async def fake_setex(key: str, ttl: int, value: str) -> bool:
        captured_keys.append(key)
        return True

    # Both apps get separate Redis mocks (always miss) to capture the key written.
    redis_a: AsyncMock = AsyncMock(spec=Redis)
    redis_a.get = AsyncMock(return_value=None)
    redis_a.setex = AsyncMock(side_effect=fake_setex)

    redis_b: AsyncMock = AsyncMock(spec=Redis)
    redis_b.get = AsyncMock(return_value=None)
    redis_b.setex = AsyncMock(side_effect=fake_setex)

    # App for workspace A
    app_a = create_app()
    user_a = _make_user()
    claims_a = _make_claims(roles=["admin"], workspace_id=ws_a)
    app_a.dependency_overrides[get_db] = _mock_get_db
    app_a.dependency_overrides[get_current_user] = lambda: user_a
    app_a.dependency_overrides[get_access_claims] = lambda: claims_a
    app_a.dependency_overrides[get_redis_dep] = lambda: redis_a

    # App for workspace B
    app_b = create_app()
    user_b = _make_user()
    claims_b = _make_claims(roles=["admin"], workspace_id=ws_b)
    app_b.dependency_overrides[get_db] = _mock_get_db
    app_b.dependency_overrides[get_current_user] = lambda: user_b
    app_b.dependency_overrides[get_access_claims] = lambda: claims_b
    app_b.dependency_overrides[get_redis_dep] = lambda: redis_b

    instances: list[AsyncMock] = []

    def make_instance(*args: Any, **kwargs: Any) -> AsyncMock:
        inst = AsyncMock()
        # Return the right overview based on call order.
        if len(instances) == 0:
            inst.overview = AsyncMock(return_value=overview_a)
        else:
            inst.overview = AsyncMock(return_value=overview_b)
        instances.append(inst)
        return inst

    with patch("app.modules.analytics.api.internal.AnalyticsService") as MockSvc:
        MockSvc.side_effect = make_instance

        async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as c_a:
            resp_a = await c_a.get("/api/internal/analytics/overview", params={"range": "30d"})

        async with AsyncClient(transport=ASGITransport(app=app_b), base_url="http://test") as c_b:
            resp_b = await c_b.get("/api/internal/analytics/overview", params={"range": "30d"})

    assert resp_a.status_code == 200
    assert resp_b.status_code == 200

    # Two distinct keys must have been written (one per workspace).
    assert len(captured_keys) == 2, f"Expected 2 cache keys, got {captured_keys}"
    key_a, key_b = captured_keys[0], captured_keys[1]
    assert key_a != key_b, "Workspace A and B must produce different cache keys"

    # Each key must contain its respective workspace_id.
    assert str(ws_a) in key_a, f"Key for WS-A must contain {ws_a}: {key_a!r}"
    assert str(ws_b) in key_b, f"Key for WS-B must contain {ws_b}: {key_b!r}"

    # Responses must differ (different currency proves different payloads).
    data_a = resp_a.json()
    data_b = resp_b.json()
    assert data_a["currency"] == "USD"
    assert data_b["currency"] == "EUR"
    assert data_a != data_b, "Two workspaces must not receive the same payload"
