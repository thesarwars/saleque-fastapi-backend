"""Unit tests for the Stripe SDK wrapper — EPIC-15 (STORY-056).

The ``stripe`` SDK itself is monkeypatched at the function level (the
wrapper is a thin, single mock seam over it) — NO real network, NO DB.

Test inventory
---------------
1.  create_customer passes idempotency_key=org_id + optional email/name,
    returns the customer id.
2.  create_customer omits email/name from the Stripe call when not given.
3.  create_subscription_checkout_session passes price/urls (+ forces
    payment_method_types=["card"]), returns the session url.
3b. create_credit_pack_checkout_session passes price/urls/metadata (+
    forces payment_method_types=["card"]), returns the session url.
4.  create_billing_portal_session passes customer/return_url, returns url.
5.  construct_event raises on an invalid signature (does not swallow it).
6.  construct_event returns the parsed event on a valid signature.
7.  retrieve_subscription passes the subscription id through and returns
    the SDK object unchanged.
8.  list_invoices passes customer_id through and returns the SDK result
    unchanged.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
import stripe
from app.integrations import stripe as stripe_wrapper


def test_create_customer_passes_idempotency_key_and_optional_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(id="cus_123")

    monkeypatch.setattr(stripe.Customer, "create", fake_create)

    org_id = str(uuid.uuid7())
    customer_id = stripe_wrapper.create_customer(org_id, email="owner@example.com", name="Acme Inc")

    assert customer_id == "cus_123"
    assert captured["idempotency_key"] == org_id
    assert captured["email"] == "owner@example.com"
    assert captured["name"] == "Acme Inc"


def test_create_customer_omits_optional_fields_when_not_provided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(id="cus_456")

    monkeypatch.setattr(stripe.Customer, "create", fake_create)

    org_id = str(uuid.uuid7())
    stripe_wrapper.create_customer(org_id)

    assert captured == {"idempotency_key": org_id}


def test_create_subscription_checkout_session_passes_params_and_returns_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(url="https://checkout.stripe.com/session_abc")

    monkeypatch.setattr(stripe.checkout.Session, "create", fake_create)

    url = stripe_wrapper.create_subscription_checkout_session(
        "cus_123",
        "price_gold_monthly",
        "https://app.saleque.com/billing/success",
        "https://app.saleque.com/billing/cancel",
    )

    assert url == "https://checkout.stripe.com/session_abc"
    assert captured["customer"] == "cus_123"
    assert captured["mode"] == "subscription"
    assert captured["payment_method_types"] == ["card"]
    assert captured["line_items"] == [{"price": "price_gold_monthly", "quantity": 1}]
    assert captured["success_url"] == "https://app.saleque.com/billing/success"
    assert captured["cancel_url"] == "https://app.saleque.com/billing/cancel"


def test_create_credit_pack_checkout_session_passes_params_and_returns_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(url="https://checkout.stripe.com/credits_abc")

    monkeypatch.setattr(stripe.checkout.Session, "create", fake_create)

    url = stripe_wrapper.create_credit_pack_checkout_session(
        "cus_123",
        "price_pack_500",
        "https://app.saleque.com/billing/success",
        "https://app.saleque.com/billing/cancel",
        {"kind": "credit_pack", "pack": "500"},
    )

    assert url == "https://checkout.stripe.com/credits_abc"
    assert captured["customer"] == "cus_123"
    assert captured["mode"] == "payment"
    assert captured["payment_method_types"] == ["card"]
    assert captured["line_items"] == [{"price": "price_pack_500", "quantity": 1}]
    assert captured["success_url"] == "https://app.saleque.com/billing/success"
    assert captured["cancel_url"] == "https://app.saleque.com/billing/cancel"
    assert captured["metadata"] == {"kind": "credit_pack", "pack": "500"}


def test_create_billing_portal_session_passes_params_and_returns_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(url="https://billing.stripe.com/portal_abc")

    monkeypatch.setattr(stripe.billing_portal.Session, "create", fake_create)

    url = stripe_wrapper.create_billing_portal_session(
        "cus_123", "https://app.saleque.com/settings/billing"
    )

    assert url == "https://billing.stripe.com/portal_abc"
    assert captured == {
        "customer": "cus_123",
        "return_url": "https://app.saleque.com/settings/billing",
    }


def test_construct_event_raises_on_bad_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_construct_event(payload: bytes, sig_header: str, secret: str) -> Any:
        raise stripe.SignatureVerificationError(  # type: ignore[no-untyped-call]
            "Invalid signature", sig_header
        )

    monkeypatch.setattr(stripe.Webhook, "construct_event", fake_construct_event)

    with pytest.raises(stripe.SignatureVerificationError):
        stripe_wrapper.construct_event(b'{"id": "evt_123"}', "bad-sig")


def test_construct_event_returns_event_on_valid_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_event: Any = SimpleNamespace(id="evt_123", type="customer.subscription.updated")
    captured: dict[str, Any] = {}

    def fake_construct_event(payload: bytes, sig_header: str, secret: str) -> Any:
        captured["payload"] = payload
        captured["sig_header"] = sig_header
        captured["secret"] = secret
        return fake_event

    monkeypatch.setattr(stripe.Webhook, "construct_event", fake_construct_event)

    event = stripe_wrapper.construct_event(b'{"id": "evt_123"}', "good-sig")

    assert event is fake_event
    assert captured["payload"] == b'{"id": "evt_123"}'
    assert captured["sig_header"] == "good-sig"


def test_retrieve_subscription_passes_id_and_returns_sdk_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_subscription: Any = SimpleNamespace(id="sub_123", status="active")
    captured: dict[str, Any] = {}

    def fake_retrieve(subscription_id: str) -> Any:
        captured["subscription_id"] = subscription_id
        return fake_subscription

    monkeypatch.setattr(stripe.Subscription, "retrieve", fake_retrieve)

    result = stripe_wrapper.retrieve_subscription("sub_123")

    assert result is fake_subscription
    assert captured["subscription_id"] == "sub_123"


def test_list_invoices_passes_customer_id_and_returns_sdk_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_invoices: Any = SimpleNamespace(data=[SimpleNamespace(id="in_123")])
    captured: dict[str, Any] = {}

    def fake_list(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_invoices

    monkeypatch.setattr(stripe.Invoice, "list", fake_list)

    result = stripe_wrapper.list_invoices("cus_123")

    assert result is fake_invoices
    assert captured == {"customer": "cus_123"}
