"""Billing API endpoints — EPIC-15 (STORY-056), T6.

Routes
------
POST /api/internal/billing/checkout/subscription   start/change a paid plan
                                                     (manage:billing:org)
POST /api/internal/billing/portal                   open the Stripe billing
                                                     portal (manage:billing:org)

Both endpoints resolve the caller's organization via ``OrganizationService``
(the only sanctioned cross-module path — see
``app.modules.subscription.service``'s module docstring) and delegate to
``SubscriptionService``, which lazily provisions a Stripe customer on demand
inside ``ensure_stripe_customer`` — callers never need to pre-provision one.

No ``/summary`` or credit-balance endpoints live here — those belong to
STORY-057/058.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import get_access_claims, get_db
from app.core.exceptions import AppError
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.subscription.schemas import (
    CheckoutSubscriptionIn,
    CheckoutUrlOut,
    PortalUrlOut,
)
from app.modules.subscription.service import SubscriptionService

router = APIRouter(prefix="/billing", tags=["billing"])


async def _get_org(session: AsyncSession, org_id: uuid.UUID) -> Any:
    """Resolve the caller's organization via OrganizationService (lazy import)."""
    from app.modules.organization.service import OrganizationService

    org = await OrganizationService(session).get_organization(org_id)
    if org is None:
        raise AppError("E_ORG_NOT_FOUND", "Organization not found", status_code=404)
    return org


@router.post(
    "/checkout/subscription",
    response_model=CheckoutUrlOut,
    dependencies=[require("manage:billing:org")],
)
async def checkout_subscription(
    body: CheckoutSubscriptionIn,
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CheckoutUrlOut:
    org = await _get_org(session, uuid.UUID(claims.org_id))
    settings = get_settings()
    url = await SubscriptionService(session).create_subscription_checkout(
        org,
        plan_id=body.plan_id,
        cycle=body.cycle,
        success_url=f"{settings.frontend_url}/settings/billing?checkout=success",
        cancel_url=f"{settings.frontend_url}/settings/billing?checkout=cancel",
    )
    await session.commit()
    return CheckoutUrlOut(url=url)


@router.post(
    "/portal",
    response_model=PortalUrlOut,
    dependencies=[require("manage:billing:org")],
)
async def billing_portal(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PortalUrlOut:
    org = await _get_org(session, uuid.UUID(claims.org_id))
    settings = get_settings()
    url = await SubscriptionService(session).create_portal_session(
        org, return_url=f"{settings.frontend_url}/settings/billing"
    )
    await session.commit()
    return PortalUrlOut(url=url)
