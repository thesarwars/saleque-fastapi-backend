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

        ``plan`` reflects the org's actual ``plan_id`` (same lazy
        ``OrganizationService`` read as ``live_status()``); MRR / last invoice /
        billing-portal URL remain None until EPIC-15 wires a billing-portal
        summary into this adapter.
        """
        from app.modules.organization.service import OrganizationService

        org = await OrganizationService(ctx.session).get_organization(ctx.organization_id)
        plan_id = org.plan_id if org is not None else None
        return {
            "plan": plan_id or "free",
            "mrr": None,
            "last_invoice": None,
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
