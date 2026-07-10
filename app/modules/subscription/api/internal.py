"""Billing API endpoints — EPIC-15 (STORY-056, STORY-057), T6.

Routes
------
POST  /api/internal/billing/checkout/subscription   start/change a paid plan
                                                      (manage:billing:org)
POST  /api/internal/billing/portal                   open the Stripe billing
                                                      portal (manage:billing:org)
GET   /api/internal/billing/summary                  read billing summary,
                                                      incl. credits (read:billing:org)
GET   /api/internal/billing/plans                    read the plan catalog
                                                      (read:billing:org)
GET   /api/internal/billing/credits                  read the credit balance
                                                      (read:billing:org)
GET   /api/internal/billing/credit-packs             read the credit-pack
                                                      catalog (read:billing:org)
POST  /api/internal/billing/checkout/credits         buy a credit pack
                                                      (manage:billing:org)
PATCH /api/internal/billing/credits/auto-recharge     toggle auto-recharge
                                                      (manage:billing:org)

All endpoints resolve the caller's organization via ``OrganizationService``
(the only sanctioned cross-module path — see
``app.modules.subscription.service``'s module docstring) and delegate to
``SubscriptionService`` / ``CreditService``. The checkout/portal endpoints
lazily provision a Stripe customer on demand inside ``ensure_stripe_customer``
— callers never need to pre-provision one. ``/summary`` and ``/credits``
additionally commit after the call because ``CreditService.get_credit_summary``
may lazily create the org's ``credit_balances`` row on first read
(STORY-057); ``/plans`` and ``/credit-packs`` are pure reads with no
DB writes and make no Stripe call either.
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
from app.modules.subscription.credit_service import CreditService
from app.modules.subscription.schemas import (
    AutoRechargeIn,
    BillingSummaryOut,
    CheckoutSubscriptionIn,
    CheckoutUrlOut,
    CreditCheckoutIn,
    CreditPackCatalogOut,
    CreditSummaryOut,
    PlanCatalogOut,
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


@router.get(
    "/summary",
    response_model=BillingSummaryOut,
    dependencies=[require("read:billing:org")],
)
async def billing_summary(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> BillingSummaryOut:
    org = await _get_org(session, uuid.UUID(claims.org_id))
    result = await SubscriptionService(session).get_billing_summary(org)
    await session.commit()  # persists a lazily-created credit_balances row, if any
    return result


@router.get(
    "/plans",
    response_model=PlanCatalogOut,
    dependencies=[require("read:billing:org")],
)
async def billing_plans(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PlanCatalogOut:
    org = await _get_org(session, uuid.UUID(claims.org_id))
    return await SubscriptionService(session).get_plan_catalog(org)


# ---------------------------------------------------------------------------
# Credits — STORY-057
# ---------------------------------------------------------------------------


@router.get(
    "/credits",
    response_model=CreditSummaryOut,
    dependencies=[require("read:billing:org")],
)
async def billing_credits(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CreditSummaryOut:
    org = await _get_org(session, uuid.UUID(claims.org_id))
    result = await CreditService(session).get_credit_summary(org)
    await session.commit()  # persists a lazily-created credit_balances row, if any
    return result


@router.get(
    "/credit-packs",
    response_model=CreditPackCatalogOut,
    dependencies=[require("read:billing:org")],
)
async def billing_credit_packs(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CreditPackCatalogOut:
    org = await _get_org(session, uuid.UUID(claims.org_id))
    return await CreditService(session).get_pack_catalog(org)


@router.post(
    "/checkout/credits",
    response_model=CheckoutUrlOut,
    dependencies=[require("manage:billing:org")],
)
async def checkout_credits(
    body: CreditCheckoutIn,
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CheckoutUrlOut:
    org = await _get_org(session, uuid.UUID(claims.org_id))
    settings = get_settings()
    url = await CreditService(session).create_credit_pack_checkout(
        org,
        pack=body.pack,
        success_url=f"{settings.frontend_url}/settings/billing?credits=success",
        cancel_url=f"{settings.frontend_url}/settings/billing?credits=cancel",
    )
    await session.commit()
    return CheckoutUrlOut(url=url)


@router.patch(
    "/credits/auto-recharge",
    response_model=CreditSummaryOut,
    dependencies=[require("manage:billing:org")],
)
async def billing_credits_auto_recharge(
    body: AutoRechargeIn,
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CreditSummaryOut:
    org = await _get_org(session, uuid.UUID(claims.org_id))
    result = await CreditService(session).set_auto_recharge(
        org, enabled=body.enabled, pack_size=body.pack_size
    )
    await session.commit()
    return result
