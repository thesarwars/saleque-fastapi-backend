"""Stripe webhook — EPIC-15 (STORY-056, STORY-057), T7.

Route: ``POST /webhooks/stripe`` (top-level, NOT under ``/api/internal`` —
Stripe cannot present our internal bearer/session auth; the request body's
HMAC signature IS the authentication, verified via
``app.integrations.stripe.construct_event``).

STORY-057 additionally dispatches ``checkout.session.completed`` here for
one-off credit-pack purchases (``session.mode == "payment"`` and
``session.metadata.kind == "credit_pack"``) — see
``_handle_checkout_session_completed`` below. Subscription checkout
(``mode == "subscription"``) does not need this event: the subscription
lifecycle is already driven by ``customer.subscription.*`` events.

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
import uuid
from typing import Any

import stripe
from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import get_redis
from app.db.rls import apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import async_session_factory
from app.integrations import stripe as stripe_billing
from app.modules.audit_log.service import AuditLogService
from app.modules.notification.service import enqueue_fanout
from app.modules.subscription.credit_service import CreditService
from app.modules.subscription.schemas import CREDIT_PACK_SIZES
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
_CHECKOUT_SESSION_EVENT_TYPES = frozenset({"checkout.session.completed"})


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
            new_notif_ids = await _dispatch(session, event)
            await session.commit()
        except Exception:
            await redis.delete(idempotency_key)
            raise
        finally:
            reset_rls_context(token)

        # Enqueue fan-out AFTER commit so the worker sees the committed rows —
        # mirrors the task/deal/activity endpoints' post-commit enqueue seam.
        enqueue_fanout(new_notif_ids)

    logger.info("billing.webhook_processed event_type=%s event_id=%s", event.type, event.id)
    return {"received": True}


async def _dispatch(session: AsyncSession, event: Any) -> list[uuid.UUID]:
    """Route *event* to the owning ``SubscriptionService`` handler.

    Subscription events additionally get a before/after plan_id comparison
    so a plan change coming off Stripe (rather than an in-app action) is
    still audited. Returns any newly-inserted notification ids (only
    ``invoice.payment_failed`` currently produces any) for the caller to
    fan out post-commit.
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
        return []
    elif event_type in _INVOICE_EVENT_TYPES:
        return await svc.apply_invoice_event(event)
    elif event_type in _PAYMENT_METHOD_EVENT_TYPES:
        await svc.apply_payment_method_event(event)
        return []
    elif event_type in _CHECKOUT_SESSION_EVENT_TYPES:
        await _handle_checkout_session_completed(session, event)
        return []
    else:
        logger.info("billing.webhook_ignored event_type=%s event_id=%s", event_type, event.id)
        return []


async def _handle_checkout_session_completed(session: AsyncSession, event: Any) -> None:
    """Handle ``checkout.session.completed`` for one-off credit-pack purchases.

    Subscription checkouts (``mode == "subscription"``) are ignored here —
    those are already fully driven by ``customer.subscription.*`` events.
    Only a payment-mode session carrying ``metadata.kind == "credit_pack"``
    (set by ``CreditService.create_credit_pack_checkout``) triggers a grant.
    """
    obj = event.data.object

    if getattr(obj, "mode", None) != "payment":
        logger.info(
            "billing.checkout_session_ignored_mode event_id=%s mode=%s",
            event.id,
            getattr(obj, "mode", None),
        )
        return

    metadata = getattr(obj, "metadata", None) or {}
    if metadata.get("kind") != "credit_pack":
        logger.info("billing.checkout_session_ignored_kind event_id=%s", event.id)
        return

    org = await _resolve_org_for_checkout_session(session, obj)
    if org is None:
        logger.warning("billing.checkout_session_unknown_org event_id=%s", event.id)
        return

    try:
        pack = int(metadata.get("pack", ""))
    except (TypeError, ValueError):
        pack = None
    if pack not in CREDIT_PACK_SIZES:
        logger.warning(
            "billing.checkout_session_invalid_pack event_id=%s pack=%s",
            event.id,
            metadata.get("pack"),
        )
        return

    await CreditService(session).grant_pack(
        org,
        pack,
        invoice_id=None,
        reason=f"stripe_checkout_session:{obj.id}",
    )


async def _resolve_org_for_checkout_session(session: AsyncSession, obj: Any) -> Any | None:
    """Resolve the org for a checkout session via its metadata or Stripe customer id.

    Prefers ``metadata.organization_id`` (set at checkout-creation time — no
    Stripe round-trip needed); falls back to the session's ``customer`` id
    via ``OrganizationService.get_by_stripe_customer_id`` if metadata is
    missing or stale.
    """
    from app.modules.organization.service import OrganizationService

    org_service = OrganizationService(session)
    metadata = getattr(obj, "metadata", None) or {}

    org_id_str = metadata.get("organization_id")
    if org_id_str:
        try:
            org = await org_service.get_organization(uuid.UUID(org_id_str))
        except ValueError:
            org = None
        if org is not None:
            return org

    customer = getattr(obj, "customer", None)
    if customer is None:
        return None
    customer_id = customer if isinstance(customer, str) else getattr(customer, "id", customer)
    return await org_service.get_by_stripe_customer_id(customer_id)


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
