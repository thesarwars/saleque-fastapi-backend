"""Endpoint tests for the billing API — EPIC-15 (STORY-056), T6.

Approach mirrors ``tests/api/integrations/test_integration_api.py``:
``dependency_overrides`` replace auth/DB, ``OrganizationService`` is patched
at its defining module (matching the lazy-import boundary — see
``tests/unit/modules/subscription/test_service.py``), and the real
``SubscriptionService`` runs with the Stripe SDK mocked at the
``app.integrations.stripe`` seam (never a locally-imported name).

Test inventory
---------------
- test_billing_routes_registered            — both routes present in app.routes.
- test_billing_routes_in_openapi_schema     — both paths present in the OpenAPI schema.
- test_checkout_subscription_owner_200      — owner (role grants '*') gets a checkout URL.
- test_checkout_subscription_member_403     — member lacks manage:billing:org -> 403.
- test_checkout_subscription_viewer_403     — viewer lacks manage:billing:org -> 403.
- test_checkout_subscription_org_not_found  — unknown org -> 404.
- test_portal_owner_200                     — owner gets a billing portal URL.
- test_portal_member_403                    — member lacks manage:billing:org -> 403.
- test_portal_viewer_403                    — viewer lacks manage:billing:org -> 403.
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
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()

_ORG_SVC = "app.modules.organization.service.OrganizationService"
_CHECKOUT_URL = "/api/internal/billing/checkout/subscription"
_PORTAL_URL = "/api/internal/billing/portal"


@dataclass
class FakeOrg:
    """Minimal stand-in satisfying the subscription module's ``_OrgLike``."""

    id: uuid.UUID
    name: str = "Acme Inc"
    stripe_customer_id: str | None = "cus_existing"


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


def test_billing_routes_in_openapi_schema() -> None:
    app = create_app()
    schema = app.openapi()
    assert _CHECKOUT_URL in schema["paths"]
    assert _PORTAL_URL in schema["paths"]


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
