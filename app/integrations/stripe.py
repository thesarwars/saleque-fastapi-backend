"""Stripe SDK wrapper — EPIC-15 (STORY-056).

Thin functions over the ``stripe`` Python SDK; this module is the SINGLE
mock seam for all Stripe calls made by the billing module's service layer.
No business logic lives here — callers own plan/price resolution, DB
writes, and webhook-event routing.

``stripe.api_key`` is configured from ``app.core.config.Settings`` on every
call via ``_configure()`` (cheap module attribute assignment) so tests can
freely swap settings between calls without needing a client object.
"""

from __future__ import annotations

from typing import Any

import stripe

from app.core.config import get_settings


def _configure() -> None:
    stripe.api_key = get_settings().stripe_secret_key


def create_customer(org_id: str, *, email: str | None = None, name: str | None = None) -> str:
    """Create a Stripe customer for an organization; return its customer id.

    The Stripe idempotency key is the organization id, so a retried call
    (e.g. after a network timeout) is guaranteed not to create a duplicate
    customer.
    """
    _configure()
    params: dict[str, Any] = {"idempotency_key": str(org_id)}
    if email is not None:
        params["email"] = email
    if name is not None:
        params["name"] = name
    customer = stripe.Customer.create(**params)
    return customer.id


def create_subscription_checkout_session(
    customer_id: str, price_id: str, success_url: str, cancel_url: str
) -> str:
    """Create a Stripe Checkout session for a subscription purchase; return its URL."""
    _configure()
    session = stripe.checkout.Session.create(
        customer=customer_id,
        mode="subscription",
        payment_method_types=["card"],
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=success_url,
        cancel_url=cancel_url,
    )
    if not session.url:
        raise ValueError("Stripe checkout session was created without a url")
    return session.url


def create_credit_pack_checkout_session(
    customer_id: str,
    price_id: str,
    success_url: str,
    cancel_url: str,
    metadata: dict[str, str],
) -> str:
    """Create a Stripe Checkout session for a one-off credit-pack purchase; return its URL.

    ``mode="payment"`` (NOT ``"subscription"``) — a credit pack is a single
    charge, never a recurring subscription item. ``metadata`` is echoed back
    on the ``checkout.session.completed`` webhook event so the handler can
    resolve the organization + pack without a second Stripe round-trip (see
    ``app.modules.subscription.api.webhooks``).
    """
    _configure()
    session = stripe.checkout.Session.create(
        customer=customer_id,
        mode="payment",
        payment_method_types=["card"],
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=success_url,
        cancel_url=cancel_url,
        metadata=metadata,
    )
    if not session.url:
        raise ValueError("Stripe checkout session was created without a url")
    return session.url


def create_billing_portal_session(customer_id: str, return_url: str) -> str:
    """Create a Stripe Billing Portal session; return its URL."""
    _configure()
    session = stripe.billing_portal.Session.create(
        customer=customer_id,
        return_url=return_url,
    )
    return session.url


def construct_event(payload: bytes, sig_header: str) -> stripe.Event:
    """Verify and parse an inbound webhook payload into a Stripe Event.

    Raises ``stripe.SignatureVerificationError`` on an invalid signature —
    callers must not swallow this; an invalid signature means the request
    did not come from Stripe.
    """
    _configure()
    event: stripe.Event = stripe.Webhook.construct_event(  # type: ignore[no-untyped-call]
        payload, sig_header, get_settings().stripe_webhook_secret
    )
    return event


def retrieve_subscription(subscription_id: str) -> stripe.Subscription:
    """Fetch the current state of a Stripe subscription."""
    _configure()
    return stripe.Subscription.retrieve(subscription_id)


def list_invoices(customer_id: str) -> stripe.ListObject[stripe.Invoice]:
    """List Stripe invoices for a customer."""
    _configure()
    return stripe.Invoice.list(customer=customer_id)
