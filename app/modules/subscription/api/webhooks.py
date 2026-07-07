"""Stripe webhook — EPIC-15 (STORY-056), T7.

Route: ``POST /webhooks/stripe`` (top-level, NOT under ``/api/internal`` —
Stripe cannot present our internal bearer/session auth; the request body's
HMAC signature IS the authentication, verified via
``app.integrations.stripe.construct_event``).

Reliability
-----------
- The RAW request body is read and signature-verified BEFORE any parsing —
  never trust a body that has already been touched by FastAPI's JSON layer,
  since the signature covers the exact bytes Stripe sent.
- Idempotency: each Stripe event id claims a Redis key
  (``stripe:webhook:<event id>``, 24h TTL) via ``SET NX``. A replayed
  delivery (Stripe retries aggressively) is a 200 no-op on the second and
  subsequent deliveries — the handler body never runs twice for one event.
- On ANY exception while processing a claimed event, the idempotency key is
  released (``DEL``) so a legitimate Stripe retry gets a fresh attempt, and
  the exception is re-raised — the app-wide handler in
  ``app.core.exceptions`` turns that into a 500, which is exactly what
  should make Stripe retry.
- Runs entirely synchronously within the request/response cycle (no
  background task) to stay well inside Stripe's 5-second webhook budget.
- RLS: this endpoint has no authenticated user/tenant context, so the
  session runs under ``set_rls_bypass(True)`` (mirrors
  ``app.workers.tasks.trash_purge``'s bypass pattern) — every write inside
  ``_dispatch`` resolves its own organization via
  ``OrganizationService.get_by_stripe_customer_id`` and scopes writes to it.
"""

from __future__ import annotations

import logging
from typing import Any

import stripe
from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import get_redis
from app.db.rls import apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import async_session_factory
from app.integrations import stripe as stripe_billing
from app.modules.audit_log.service import AuditLogService
from app.modules.subscription.service import SubscriptionService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["billing-webhooks"])

_IDEMPOTENCY_TTL_SECONDS = 86400

_SUBSCRIPTION_EVENT_TYPES = frozenset(
    {
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.paused",
        "customer.subscription.resumed",
        "customer.subscription.deleted",
    }
)
_INVOICE_EVENT_TYPES = frozenset({"invoice.paid", "invoice.payment_failed"})
_PAYMENT_METHOD_EVENT_TYPES = frozenset(
    {
        "payment_method.attached",
        "payment_method.updated",
        "payment_method.detached",
    }
)


@router.post("/webhooks/stripe", status_code=status.HTTP_200_OK)
async def stripe_webhook(request: Request) -> dict[str, bool]:
    # Raw bytes FIRST — the signature is computed over the exact wire body.
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")

    try:
        event = stripe_billing.construct_event(payload, sig)
    except (stripe.SignatureVerificationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid Stripe signature") from exc

    redis = get_redis()
    idempotency_key = f"stripe:webhook:{event.id}"
    claimed = await redis.set(idempotency_key, "1", nx=True, ex=_IDEMPOTENCY_TTL_SECONDS)
    if not claimed:
        logger.info("billing.webhook_replayed event_type=%s event_id=%s", event.type, event.id)
        return {"received": True}

    async with async_session_factory() as session:
        token = set_rls_bypass(True)
        try:
            await apply_session_rls(session)
            await _dispatch(session, event)
            await session.commit()
        except Exception:
            await redis.delete(idempotency_key)
            raise
        finally:
            reset_rls_context(token)

    logger.info("billing.webhook_processed event_type=%s event_id=%s", event.type, event.id)
    return {"received": True}


async def _dispatch(session: AsyncSession, event: Any) -> None:
    """Route *event* to the owning ``SubscriptionService`` handler.

    Subscription events additionally get a before/after plan_id comparison
    so a plan change coming off Stripe (rather than an in-app action) is
    still audited.
    """
    event_type: str = event.type
    svc = SubscriptionService(session)

    if event_type in _SUBSCRIPTION_EVENT_TYPES:
        org = await _resolve_org_for_subscription_event(session, event)
        old_plan_id = org.plan_id if org is not None else None

        await svc.apply_subscription_event(event)

        if org is not None and org.plan_id != old_plan_id:
            await AuditLogService(session).record(
                action="billing.plan_changed",
                organization_id=org.id,
                user_id=None,
                resource_type="organization",
                resource_id=str(org.id),
                metadata={
                    "from": old_plan_id,
                    "to": org.plan_id,
                    "stripe_event_id": event.id,
                },
            )
    elif event_type in _INVOICE_EVENT_TYPES:
        await svc.apply_invoice_event(event)
    elif event_type in _PAYMENT_METHOD_EVENT_TYPES:
        await svc.apply_payment_method_event(event)
    else:
        logger.info("billing.webhook_ignored event_type=%s event_id=%s", event_type, event.id)


async def _resolve_org_for_subscription_event(session: AsyncSession, event: Any) -> Any | None:
    """Resolve the org for a ``customer.subscription.*`` event via OrganizationService.

    Uses the customer id embedded on the event's own subscription object —
    no extra Stripe round-trip is needed just to identify the tenant.
    Returns ``None`` when the customer is unknown; the audit step is then
    skipped (``apply_subscription_event`` already logs the unknown-customer
    case with a stable event name).
    """
    from app.modules.organization.service import OrganizationService

    customer = event.data.object.customer
    customer_id = customer if isinstance(customer, str) else getattr(customer, "id", customer)
    return await OrganizationService(session).get_by_stripe_customer_id(customer_id)
