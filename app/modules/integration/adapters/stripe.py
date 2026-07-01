"""Stripe adapter — EPIC-24, STORY-075 (T6).

Stripe billing is a Free-plan stub: the integration is present in the
catalogue so the UI can surface a billing widget, but no real OAuth/API-key
flow is wired here — that lives in EPIC-15.  Both connect() and disconnect()
immediately return 422 E_NOT_AVAILABLE to signal that the flow is not yet
available on the Free plan.

``config()`` returns a degraded Free-plan summary dict (MRR, last invoice,
billing-portal URL — all None) so the UI can render a read-only card without
crashing.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError
from app.modules.integration.adapters.base import Adapter, AdapterContext
from app.modules.integration.schemas import ConfigPatchRequest, ConnectResponse

_NOT_AVAILABLE_MSG = (
    "Stripe connect is not available on the Free plan "
    "(billing lives in EPIC-15)."
)


class StripeAdapter(Adapter):
    """Non-connectable, degraded billing stub for the Free plan."""

    @property
    def kind(self) -> str:
        return "stripe"

    @property
    def display(self) -> dict[str, Any]:
        return {
            "name": "Stripe",
            "description": (
                "Subscription billing and invoicing powered by Stripe. "
                "Available on paid plans."
            ),
            "category": "payments",
            "connectable": False,
            "degraded": True,
            # 'disconnected' is the correct default: connectable=False and
            # degraded=True already signal to the FE that this is a Free-plan
            # fallback; the UI renders a locked / upgrade-required badge.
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

    async def config(self, ctx: AdapterContext) -> dict[str, Any]:
        """Return a degraded Free-plan summary dict (all values None)."""
        return {
            "plan": "free",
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
