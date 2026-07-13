"""Stripe adapter — EPIC-24, STORY-075 (T6); live status wired in EPIC-24 follow-up.

Stripe billing itself is owned by EPIC-15 (see app/modules/subscription/); this
adapter only surfaces a read-only marketplace card for it — no real OAuth/
API-key connect flow is wired here.  Both connect() and disconnect() always
return 422 E_NOT_AVAILABLE: billing is managed from the Billing page, not the
integrations marketplace.

``live_status()`` reflects the org's REAL subscription plan (via a lazy
``OrganizationService`` read — the same cross-module seam
``app/modules/subscription/service.py`` and
``app/modules/attachment/service.py`` already use): 'connected' when the org
is on a paid plan, 'disconnected' on the Free plan. ``config()`` mirrors the
same real plan_id instead of a hardcoded 'free'.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError
from app.modules.integration.adapters.base import Adapter, AdapterContext
from app.modules.integration.schemas import ConfigPatchRequest, ConnectResponse

_NOT_AVAILABLE_MSG = (
    "Stripe connect is not available from the integrations marketplace "
    "(billing is managed on the Billing page)."
)


class StripeAdapter(Adapter):
    """Non-connectable billing card whose status mirrors the org's real plan."""

    @property
    def kind(self) -> str:
        return "stripe"

    @property
    def display(self) -> dict[str, Any]:
        return {
            "name": "Stripe",
            "description": (
                "Subscription billing and invoices, managed on the Billing page."
            ),
            "category": "payments",
            "connectable": False,
            "degraded": False,
            "default_status": "disconnected",
        }

    async def connect(self, ctx: AdapterContext) -> ConnectResponse:
        raise AppError(
            code="E_NOT_AVAILABLE",
            message=_NOT_AVAILABLE_MSG,
            status_code=422,
        )

    async def disconnect(self, ctx: AdapterContext) -> None:
        raise AppError(
            code="E_NOT_AVAILABLE",
            message=_NOT_AVAILABLE_MSG,
            status_code=422,
        )

    async def live_status(self, ctx: AdapterContext) -> str | None:
        """Return 'connected' when the org is on a paid plan, else 'disconnected'.

        Lazy import — the ONLY path this adapter uses to touch organizations
        (mirrors ``app/modules/subscription/service.py``'s ``_org_service()``).
        """
        from app.modules.organization.service import OrganizationService

        org = await OrganizationService(ctx.session).get_organization(ctx.organization_id)
        plan_id = org.plan_id if org is not None else None
        return "disconnected" if plan_id in (None, "free") else "connected"

    async def config(self, ctx: AdapterContext) -> dict[str, Any]:
        """Return the org's real billing plan summary.

        ``plan``, ``mrr`` and ``last_invoice`` are drawn from the EPIC-15
        billing summary — the same read-only source the Billing settings page
        uses, so the two never disagree. ``mrr`` is the monthly-equivalent of
        the current plan in dollars (a yearly plan is divided by 12).

        ``billing_portal_url`` stays None: generating a Stripe portal URL is a
        live API call, wasteful per card render, and the real portal button
        already lives on Settings → Billing (``POST /billing/portal``). The
        card degrades to no portal link rather than doing that work here.
        """
        from app.modules.organization.service import OrganizationService

        org = await OrganizationService(ctx.session).get_organization(ctx.organization_id)
        if org is None:
            return {"plan": "free", "mrr": None, "last_invoice": None, "billing_portal_url": None}

        from app.modules.subscription.service import SubscriptionService

        summary = await SubscriptionService(ctx.session).get_billing_summary(org)
        plan = summary.plan

        # Monthly recurring revenue in dollars; a yearly plan spreads over 12.
        monthly_cents = plan.price_cents / 12 if plan.cycle == "yearly" else plan.price_cents
        mrr = round(monthly_cents / 100, 2)

        last_invoice: str | None = None
        if summary.invoices:
            latest = summary.invoices[0]  # get_by_org orders issued_at DESC
            amount = latest.amount_cents / 100
            issued = latest.issued_at.strftime("%b %-d, %Y")
            last_invoice = f"${amount:,.2f} · {issued}"

        return {
            "plan": plan.plan_id or "free",
            "mrr": mrr,
            "last_invoice": last_invoice,
            "billing_portal_url": None,
        }

    async def update_config(
        self,
        ctx: AdapterContext,
        patch: ConfigPatchRequest,
    ) -> dict[str, Any]:
        raise AppError(
            code="E_NOT_AVAILABLE",
            message=_NOT_AVAILABLE_MSG,
            status_code=422,
        )

    async def notify(
        self,
        ctx: AdapterContext,
        event_kind: str,
        payload: dict[str, Any],
    ) -> None:
        # Stripe does not route event notifications; no-op.
        return
