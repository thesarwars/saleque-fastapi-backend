"""Endpoint tests for the billing API — EPIC-15 (STORY-056/058), T6.

Approach mirrors ``tests/api/integrations/test_integration_api.py``:
``dependency_overrides`` replace auth/DB, ``OrganizationService`` is patched
at its defining module (matching the lazy-import boundary — see
``tests/unit/modules/subscription/test_service.py``), and the real
``SubscriptionService`` runs with the Stripe SDK mocked at the
``app.integrations.stripe`` seam (never a locally-imported name).

Test inventory
---------------
- test_billing_routes_registered            — all three routes present in app.routes.
- test_billing_routes_in_openapi_schema     — all three paths present in the OpenAPI schema.
- test_checkout_subscription_owner_200      — owner (role grants '*') gets a checkout URL.
- test_checkout_subscription_member_403     — member lacks manage:billing:org -> 403.
- test_checkout_subscription_viewer_403     — viewer lacks manage:billing:org -> 403.
- test_checkout_subscription_org_not_found  — unknown org -> 404.
- test_portal_owner_200                     — owner gets a billing portal URL.
- test_portal_member_403                    — member lacks manage:billing:org -> 403.
- test_portal_viewer_403                    — viewer lacks manage:billing:org -> 403.
- test_billing_summary_owner_200            — owner ('*') gets the summary.
- test_billing_summary_admin_200            — admin has read:billing:org (not
  manage) -> 200; proves the two routes use distinct permissions.
- test_billing_summary_member_403           — member lacks read:billing:org -> 403.
- test_billing_summary_viewer_403           — viewer lacks read:billing:org -> 403.
- test_billing_summary_org_not_found_404    — unknown org -> 404.
- test_billing_plans_owner_200               — owner ('*') gets the 4-item plan catalog.
- test_billing_plans_admin_200                — admin has read:billing:org -> 200.
- test_billing_plans_member_403               — member lacks read:billing:org -> 403.
- test_billing_plans_viewer_403               — viewer lacks read:billing:org -> 403.
- test_billing_plans_org_not_found_404        — unknown org -> 404.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.subscription.schemas import (
    BillingSummaryOut,
    PlanCatalogItemOut,
    PlanCatalogOut,
    PlanSummaryOut,
)
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()

_ORG_SVC = "app.modules.organization.service.OrganizationService"
_CHECKOUT_URL = "/api/internal/billing/checkout/subscription"
_PORTAL_URL = "/api/internal/billing/portal"
_SUMMARY_URL = "/api/internal/billing/summary"
_PLANS_URL = "/api/internal/billing/plans"


@dataclass
class FakeOrg:
    """Minimal stand-in satisfying the subscription module's ``_OrgLike``."""

    id: uuid.UUID
    name: str = "Acme Inc"
    stripe_customer_id: str | None = "cus_existing"
    default_currency: str = "USD"


def _make_claims(roles: list[str]) -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=roles,
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db() -> Any:
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _make_app(roles: list[str]) -> FastAPI:
    app = create_app()
    claims = _make_claims(roles)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


def _org_service_mock(org: FakeOrg | None) -> AsyncMock:
    instance = AsyncMock()
    instance.get_organization = AsyncMock(return_value=org)
    return instance


# ---------------------------------------------------------------------------
# Route registration
# ---------------------------------------------------------------------------


def test_billing_routes_registered() -> None:
    app = create_app()
    route_set = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    assert (_CHECKOUT_URL, frozenset({"POST"})) in route_set
    assert (_PORTAL_URL, frozenset({"POST"})) in route_set
    assert (_SUMMARY_URL, frozenset({"GET"})) in route_set
    assert (_PLANS_URL, frozenset({"GET"})) in route_set


def test_billing_routes_in_openapi_schema() -> None:
    app = create_app()
    schema = app.openapi()
    assert _CHECKOUT_URL in schema["paths"]
    assert _PORTAL_URL in schema["paths"]
    assert _SUMMARY_URL in schema["paths"]
    assert _PLANS_URL in schema["paths"]


# ---------------------------------------------------------------------------
# POST /checkout/subscription
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_checkout_subscription_owner_200() -> None:
    app = _make_app(["owner"])
    org = FakeOrg(id=_ORG_ID)

    with (
        patch(_ORG_SVC) as MockOrgSvc,
        patch(
            "app.integrations.stripe.create_subscription_checkout_session",
            return_value="https://checkout.stripe.com/abc",
        ) as mock_checkout,
    ):
        MockOrgSvc.return_value = _org_service_mock(org)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                _CHECKOUT_URL, json={"plan_id": "gold", "cycle": "monthly"}
            )

    assert response.status_code == 200
    assert response.json() == {"url": "https://checkout.stripe.com/abc"}
    mock_checkout.assert_called_once()


@pytest.mark.asyncio
async def test_checkout_subscription_member_403() -> None:
    app = _make_app(["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(_CHECKOUT_URL, json={"plan_id": "gold", "cycle": "monthly"})

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_checkout_subscription_viewer_403() -> None:
    app = _make_app(["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(_CHECKOUT_URL, json={"plan_id": "gold", "cycle": "monthly"})

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_checkout_subscription_org_not_found_404() -> None:
    app = _make_app(["owner"])

    with patch(_ORG_SVC) as MockOrgSvc:
        MockOrgSvc.return_value = _org_service_mock(None)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                _CHECKOUT_URL, json={"plan_id": "gold", "cycle": "monthly"}
            )

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# POST /portal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_portal_owner_200() -> None:
    app = _make_app(["owner"])
    org = FakeOrg(id=_ORG_ID)

    with (
        patch(_ORG_SVC) as MockOrgSvc,
        patch(
            "app.integrations.stripe.create_billing_portal_session",
            return_value="https://billing.stripe.com/session",
        ) as mock_portal,
    ):
        MockOrgSvc.return_value = _org_service_mock(org)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(_PORTAL_URL)

    assert response.status_code == 200
    assert response.json() == {"url": "https://billing.stripe.com/session"}
    mock_portal.assert_called_once()


@pytest.mark.asyncio
async def test_portal_member_403() -> None:
    app = _make_app(["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(_PORTAL_URL)

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_portal_viewer_403() -> None:
    app = _make_app(["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(_PORTAL_URL)

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# GET /summary
# ---------------------------------------------------------------------------

_SUMMARY_OUT = BillingSummaryOut(
    plan=PlanSummaryOut(
        plan_id="gold",
        name="Gold",
        price_cents=4900,
        currency="USD",
        cycle="monthly",
        status="active",
        current_period_end=None,
        cancel_at_period_end=False,
        trial_end=None,
    ),
    methods=[],
    invoices=[],
    credits=None,
)


@pytest.mark.asyncio
async def test_billing_summary_owner_200() -> None:
    app = _make_app(["owner"])
    org = FakeOrg(id=_ORG_ID)

    with (
        patch(_ORG_SVC) as MockOrgSvc,
        patch(
            "app.modules.subscription.service.SubscriptionService.get_billing_summary",
            new=AsyncMock(return_value=_SUMMARY_OUT),
        ),
    ):
        MockOrgSvc.return_value = _org_service_mock(org)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_SUMMARY_URL)

    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {"plan", "methods", "invoices", "credits"}
    assert body["credits"] is None


@pytest.mark.asyncio
async def test_billing_summary_admin_200() -> None:
    """Admin has read:billing:org but NOT manage:billing:org -> still 200."""
    app = _make_app(["admin"])
    org = FakeOrg(id=_ORG_ID)

    with (
        patch(_ORG_SVC) as MockOrgSvc,
        patch(
            "app.modules.subscription.service.SubscriptionService.get_billing_summary",
            new=AsyncMock(return_value=_SUMMARY_OUT),
        ),
    ):
        MockOrgSvc.return_value = _org_service_mock(org)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_SUMMARY_URL)

    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {"plan", "methods", "invoices", "credits"}
    assert body["credits"] is None


@pytest.mark.asyncio
async def test_billing_summary_member_403() -> None:
    app = _make_app(["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(_SUMMARY_URL)

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_billing_summary_viewer_403() -> None:
    app = _make_app(["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(_SUMMARY_URL)

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_billing_summary_org_not_found_404() -> None:
    app = _make_app(["owner"])

    with patch(_ORG_SVC) as MockOrgSvc:
        MockOrgSvc.return_value = _org_service_mock(None)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_SUMMARY_URL)

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# GET /plans
# ---------------------------------------------------------------------------

_PLAN_CATALOG_OUT = PlanCatalogOut(
    plans=[
        PlanCatalogItemOut(
            plan_id="silver", name="Silver", cycle="monthly", price_cents=1900, currency="USD"
        ),
        PlanCatalogItemOut(
            plan_id="silver", name="Silver", cycle="yearly", price_cents=19000, currency="USD"
        ),
        PlanCatalogItemOut(
            plan_id="gold", name="Gold", cycle="monthly", price_cents=4900, currency="USD"
        ),
        PlanCatalogItemOut(
            plan_id="gold", name="Gold", cycle="yearly", price_cents=49000, currency="USD"
        ),
    ]
)


@pytest.mark.asyncio
async def test_billing_plans_owner_200() -> None:
    app = _make_app(["owner"])
    org = FakeOrg(id=_ORG_ID)

    with (
        patch(_ORG_SVC) as MockOrgSvc,
        patch(
            "app.modules.subscription.service.SubscriptionService.get_plan_catalog",
            new=AsyncMock(return_value=_PLAN_CATALOG_OUT),
        ),
    ):
        MockOrgSvc.return_value = _org_service_mock(org)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_PLANS_URL)

    assert response.status_code == 200
    body = response.json()
    assert len(body["plans"]) == 4
    pairs = {(p["plan_id"], p["cycle"]): p["price_cents"] for p in body["plans"]}
    assert pairs == {
        ("silver", "monthly"): 1900,
        ("silver", "yearly"): 19000,
        ("gold", "monthly"): 4900,
        ("gold", "yearly"): 49000,
    }


@pytest.mark.asyncio
async def test_billing_plans_admin_200() -> None:
    """Admin has read:billing:org (not manage) -> still 200."""
    app = _make_app(["admin"])
    org = FakeOrg(id=_ORG_ID)

    with (
        patch(_ORG_SVC) as MockOrgSvc,
        patch(
            "app.modules.subscription.service.SubscriptionService.get_plan_catalog",
            new=AsyncMock(return_value=_PLAN_CATALOG_OUT),
        ),
    ):
        MockOrgSvc.return_value = _org_service_mock(org)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_PLANS_URL)

    assert response.status_code == 200
    assert len(response.json()["plans"]) == 4


@pytest.mark.asyncio
async def test_billing_plans_member_403() -> None:
    app = _make_app(["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(_PLANS_URL)

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_billing_plans_viewer_403() -> None:
    app = _make_app(["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(_PLANS_URL)

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_billing_plans_org_not_found_404() -> None:
    app = _make_app(["owner"])

    with patch(_ORG_SVC) as MockOrgSvc:
        MockOrgSvc.return_value = _org_service_mock(None)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_PLANS_URL)

    assert response.status_code == 404
