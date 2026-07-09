"""One-off billing backfill from Stripe → local DB (recovery tool).

Use when a subscription was purchased in Stripe but the local `subscriptions`
/ `invoices` / `billing_methods` tables were never populated because the
webhook was not delivered (e.g. no `stripe listen` forwarder was running).

It reconstructs local state the SAME way the webhook would have, by
synthesising the relevant Stripe events and driving them through the exact
production handlers (`SubscriptionService.apply_*_event`), which re-fetch
authoritative state from Stripe. Runs under an RLS-bypass session, mirroring
`app/modules/subscription/api/webhooks.py`.

Usage (from the backend dir, with the project venv):
    uv run python scripts/backfill_billing.py cus_XXXXXXXXXXXXX

If no customer id is given it backfills every organization that has a
`stripe_customer_id` set.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from types import SimpleNamespace
from typing import Any

import stripe

from app.core.config import get_settings
from app.db.rls import apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import async_session_factory
from app.modules.auth.models import User  # noqa: F401 — registers `users` for organizations.owner_user_id FK
from app.modules.subscription.service import SubscriptionService

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("backfill_billing")


def _event(event_type: str, obj: Any) -> SimpleNamespace:
    """Synthesise a minimal Stripe-event-shaped object for the handlers."""
    return SimpleNamespace(type=event_type, id="manual_backfill", data=SimpleNamespace(object=obj))


async def _customer_ids(session: Any, explicit: str | None) -> list[str]:
    if explicit:
        return [explicit]
    from app.modules.organization.service import OrganizationService  # lazy, boundary

    # No bulk accessor on the service; read the ids directly for this one-off.
    from sqlalchemy import text

    rows = await session.execute(
        text("SELECT stripe_customer_id FROM organizations WHERE stripe_customer_id IS NOT NULL")
    )
    _ = OrganizationService  # keep the boundary import meaningful/linted
    return [r[0] for r in rows.fetchall()]


async def _backfill_customer(svc: SubscriptionService, customer_id: str) -> None:
    logger.info("backfill.start customer_id=%s", customer_id)

    # 1) Subscription — apply_subscription_event only needs .data.object.id and
    #    re-fetches everything else from Stripe. Take the most recent one.
    subs = stripe.Subscription.list(customer=customer_id, status="all", limit=10)
    if not subs.data:
        logger.warning("backfill.no_subscription customer_id=%s — nothing to do", customer_id)
        return
    sub = subs.data[0]
    await svc.apply_subscription_event(
        _event("customer.subscription.created", SimpleNamespace(id=sub.id, customer=customer_id))
    )
    logger.info("backfill.subscription_applied sub_id=%s status=%s", sub.id, sub.status)

    # 2) Payment methods — mirrors payment_method.attached. Lists ALL
    #    attached payment methods regardless of type (e.g. "card", "link")
    #    so non-card methods still get a billing_methods row.
    if hasattr(stripe.Customer, "list_payment_methods"):
        pms = stripe.Customer.list_payment_methods(customer_id)
    else:
        pms = stripe.PaymentMethod.list(customer=customer_id)
    for pm in pms.data:
        await svc.apply_payment_method_event(_event("payment_method.attached", pm))
    logger.info("backfill.payment_methods_applied count=%d", len(pms.data))

    # 3) Invoices — mirrors invoice.paid for each already-paid invoice.
    invoices = stripe.Invoice.list(customer=customer_id, limit=100)
    paid = [inv for inv in invoices.data if getattr(inv, "status", None) == "paid"]
    for inv in paid:
        await svc.apply_invoice_event(_event("invoice.paid", inv))
    logger.info("backfill.invoices_applied count=%d", len(paid))


async def main() -> None:
    explicit = sys.argv[1] if len(sys.argv) > 1 else None
    stripe.api_key = get_settings().stripe_secret_key

    async with async_session_factory() as session:
        token = set_rls_bypass(True)
        try:
            await apply_session_rls(session)
            svc = SubscriptionService(session)
            customer_ids = await _customer_ids(session, explicit)
            if not customer_ids:
                logger.warning("backfill.no_customers — no org has a stripe_customer_id")
                return
            for cid in customer_ids:
                await _backfill_customer(svc, cid)
            await session.commit()
            logger.info("backfill.committed customers=%d", len(customer_ids))
        except Exception:
            await session.rollback()
            raise
        finally:
            reset_rls_context(token)


if __name__ == "__main__":
    asyncio.run(main())
