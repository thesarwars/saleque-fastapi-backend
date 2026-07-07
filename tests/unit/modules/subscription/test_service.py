"""Unit tests for SubscriptionService — EPIC-15 (STORY-056), T4.

All DB/Stripe calls are mocked — no real DB, no real Stripe network calls.
Repositories are monkeypatched directly on the service instance (mirrors
``tests/unit/modules/organization/test_membership_service.py``); Stripe
calls are patched on the ``app.integrations.stripe`` MODULE (the single
mock seam — see ``app/modules/subscription/service.py``'s module
docstring), never on a locally-imported name, so the same patch works
regardless of how the service references the function internally.
``OrganizationService`` (the only path this module uses to touch
organizations) is patched at its defining module, matching how the lazy
import resolves it at call time.

Test inventory
---------------
- ensure_stripe_customer: idempotent (no 2nd Stripe call) vs. provisions +
  persists via OrganizationService when missing.
- Price<->plan mapping, both directions; checkout/portal call Stripe with
  the resolved price id / customer id.
- Status mapping table (including the 'paused' entry) + unknown-status
  fallback.
- apply_subscription_event: created/updated (+ cancel-at-period-end stays
  'active'), paused, resumed (active + trialing), deleted; unknown
  customer/price short-circuit with no write.
- apply_invoice_event: paid, payment_failed (+ subscription -> past_due);
  unknown customer short-circuits.
- apply_payment_method_event: upserts the billing_methods row.
"""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.core.config import Settings
from app.modules.subscription.service import (
    ALLOWED_STATUSES,
    SubscriptionService,
    _map_status,
)

_ORG_SVC = "app.modules.organization.service.OrganizationService"


@dataclass
class FakeOrg:
    """Minimal stand-in satisfying the module's structural ``_OrgLike``."""

    id: uuid.UUID
    name: str = "Acme Inc"
    stripe_customer_id: str | None = None


def _settings() -> Settings:
    return Settings(
        STRIPE_PRICE_SILVER_MONTHLY="price_silver_m",
        STRIPE_PRICE_SILVER_YEARLY="price_silver_y",
        STRIPE_PRICE_GOLD_MONTHLY="price_gold_m",
        STRIPE_PRICE_GOLD_YEARLY="price_gold_y",
    )


def _service() -> SubscriptionService:
    svc = SubscriptionService(AsyncMock(), settings=_settings())
    svc._subscriptions = AsyncMock()
    svc._invoices = AsyncMock()
    svc._billing_methods = AsyncMock()
    return svc


def _org_service_mock(org: FakeOrg | None) -> AsyncMock:
    instance = AsyncMock()
    instance.get_by_stripe_customer_id = AsyncMock(return_value=org)
    return instance


def _fake_item(price_id: str, start: int, end: int) -> SimpleNamespace:
    return SimpleNamespace(
        price=SimpleNamespace(id=price_id),
        current_period_start=start,
        current_period_end=end,
    )


def _fake_subscription(
    *,
    sub_id: str,
    customer_id: str,
    status: str,
    price_id: str,
    cancel_at_period_end: bool = False,
    trial_end: int | None = None,
    period_start: int = 1_700_000_000,
    period_end: int = 1_702_600_000,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=sub_id,
        customer=customer_id,
        status=status,
        cancel_at_period_end=cancel_at_period_end,
        trial_end=trial_end,
        items=SimpleNamespace(data=[_fake_item(price_id, period_start, period_end)]),
    )


def _fake_invoice(
    *,
    invoice_id: str,
    customer_id: str,
    amount_due: int = 2900,
    number: str = "INV-1",
    created: int = 1_700_000_000,
    subscription: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=invoice_id,
        customer=customer_id,
        number=number,
        description=None,
        amount_due=amount_due,
        currency="usd",
        created=created,
        invoice_pdf="https://stripe.example/inv.pdf",
        subscription=subscription,
    )


def _fake_payment_method(
    *,
    pm_id: str,
    customer_id: str,
    brand: str = "visa",
    last4: str = "4242",
    exp_month: int = 1,
    exp_year: int = 2030,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=pm_id,
        customer=customer_id,
        card=SimpleNamespace(brand=brand, last4=last4, exp_month=exp_month, exp_year=exp_year),
    )


def _fake_event(event_type: str, obj: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(type=event_type, data=SimpleNamespace(object=obj))


# ===========================================================================
# ensure_stripe_customer
# ===========================================================================


@pytest.mark.asyncio
async def test_ensure_stripe_customer_idempotent_when_already_set() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7(), stripe_customer_id="cus_existing")

    with patch("app.integrations.stripe.create_customer") as mock_create:
        result = await svc.ensure_stripe_customer(org)

    assert result == "cus_existing"
    mock_create.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_stripe_customer_provisions_when_missing() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7(), name="Acme Inc", stripe_customer_id=None)

    with (
        patch("app.integrations.stripe.create_customer", return_value="cus_new") as mock_create,
        patch(_ORG_SVC) as MockOrgSvc,
    ):
        instance = AsyncMock()
        MockOrgSvc.return_value = instance

        result = await svc.ensure_stripe_customer(org)

    assert result == "cus_new"
    mock_create.assert_called_once_with(str(org.id), name="Acme Inc")
    instance.set_stripe_customer_id.assert_awaited_once_with(org.id, "cus_new")
    assert org.stripe_customer_id == "cus_new"


# ===========================================================================
# Price <-> plan mapping + checkout/portal
# ===========================================================================


def test_price_plan_mapping_both_directions() -> None:
    svc = _service()
    assert svc._price_for("silver", "monthly") == "price_silver_m"
    assert svc._price_for("silver", "yearly") == "price_silver_y"
    assert svc._price_for("gold", "monthly") == "price_gold_m"
    assert svc._price_for("gold", "yearly") == "price_gold_y"

    assert svc._plan_cycle_for("price_silver_m") == ("silver", "monthly")
    assert svc._plan_cycle_for("price_gold_y") == ("gold", "yearly")
    assert svc._plan_cycle_for("price_does_not_exist") is None


@pytest.mark.asyncio
async def test_create_subscription_checkout_resolves_price_and_calls_stripe() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7(), stripe_customer_id="cus_1")

    with patch(
        "app.integrations.stripe.create_subscription_checkout_session",
        return_value="https://checkout.stripe.com/abc",
    ) as mock_checkout:
        url = await svc.create_subscription_checkout(
            org,
            plan_id="gold",
            cycle="monthly",
            success_url="https://app.example/success",
            cancel_url="https://app.example/cancel",
        )

    assert url == "https://checkout.stripe.com/abc"
    mock_checkout.assert_called_once_with(
        "cus_1", "price_gold_m", "https://app.example/success", "https://app.example/cancel"
    )


@pytest.mark.asyncio
async def test_create_portal_session_calls_stripe() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7(), stripe_customer_id="cus_1")

    with patch(
        "app.integrations.stripe.create_billing_portal_session",
        return_value="https://billing.stripe.com/session",
    ) as mock_portal:
        url = await svc.create_portal_session(org, return_url="https://app.example/settings")

    assert url == "https://billing.stripe.com/session"
    mock_portal.assert_called_once_with("cus_1", "https://app.example/settings")


# ===========================================================================
# Status mapping
# ===========================================================================


@pytest.mark.parametrize(
    ("stripe_status", "expected"),
    [
        ("trialing", "trialing"),
        ("active", "active"),
        ("past_due", "past_due"),
        ("unpaid", "past_due"),
        ("incomplete", "past_due"),
        ("incomplete_expired", "expired"),
        ("paused", "paused"),
        ("canceled", "canceled"),
    ],
)
def test_status_mapping_table(stripe_status: str, expected: str) -> None:
    assert _map_status(stripe_status) == expected


def test_status_mapping_unknown_status_falls_back_to_past_due() -> None:
    assert _map_status("some_future_stripe_status") == "past_due"


def test_allowed_statuses_includes_paused() -> None:
    assert "paused" in ALLOWED_STATUSES


# ===========================================================================
# apply_subscription_event
# ===========================================================================


@pytest.mark.asyncio
async def test_apply_subscription_event_created_upserts_and_sets_org_plan() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    sub = _fake_subscription(
        sub_id="sub_1", customer_id="cus_1", status="active", price_id="price_gold_m"
    )
    event = _fake_event("customer.subscription.created", SimpleNamespace(id="sub_1"))

    with (
        patch("app.integrations.stripe.retrieve_subscription", return_value=sub),
        patch(_ORG_SVC) as MockOrgSvc,
    ):
        org_instance = _org_service_mock(org)
        MockOrgSvc.return_value = org_instance

        await svc.apply_subscription_event(event)

    svc._subscriptions.upsert.assert_awaited_once()
    kwargs = svc._subscriptions.upsert.await_args.kwargs
    assert kwargs["organization_id"] == org_id
    assert kwargs["stripe_subscription_id"] == "sub_1"
    assert kwargs["plan_id"] == "gold"
    assert kwargs["cycle"] == "monthly"
    assert kwargs["status"] == "active"
    assert kwargs["cancel_at_period_end"] is False
    org_instance.set_plan_id.assert_awaited_once_with(org_id, "gold")


@pytest.mark.asyncio
async def test_apply_subscription_event_updated_cancel_at_period_end_keeps_active() -> None:
    """Cancel-at-period-end scenario: status stays 'active' until 'deleted'."""
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    sub = _fake_subscription(
        sub_id="sub_1",
        customer_id="cus_1",
        status="active",
        price_id="price_gold_m",
        cancel_at_period_end=True,
    )
    event = _fake_event("customer.subscription.updated", SimpleNamespace(id="sub_1"))

    with (
        patch("app.integrations.stripe.retrieve_subscription", return_value=sub),
        patch(_ORG_SVC) as MockOrgSvc,
    ):
        org_instance = _org_service_mock(org)
        MockOrgSvc.return_value = org_instance

        await svc.apply_subscription_event(event)

    kwargs = svc._subscriptions.upsert.await_args.kwargs
    assert kwargs["status"] == "active"
    assert kwargs["cancel_at_period_end"] is True
    org_instance.set_plan_id.assert_awaited_once_with(org_id, "gold")


@pytest.mark.asyncio
async def test_apply_subscription_event_paused_sets_status_no_plan_change() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    sub = _fake_subscription(
        sub_id="sub_1", customer_id="cus_1", status="paused", price_id="price_gold_m"
    )
    event = _fake_event("customer.subscription.paused", SimpleNamespace(id="sub_1"))

    with (
        patch("app.integrations.stripe.retrieve_subscription", return_value=sub),
        patch(_ORG_SVC) as MockOrgSvc,
    ):
        org_instance = _org_service_mock(org)
        MockOrgSvc.return_value = org_instance

        await svc.apply_subscription_event(event)

    kwargs = svc._subscriptions.upsert.await_args.kwargs
    assert kwargs["status"] == "paused"
    org_instance.set_plan_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_subscription_event_resumed_sets_status_active_no_plan_change() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    sub = _fake_subscription(
        sub_id="sub_1", customer_id="cus_1", status="active", price_id="price_gold_m"
    )
    event = _fake_event("customer.subscription.resumed", SimpleNamespace(id="sub_1"))

    with (
        patch("app.integrations.stripe.retrieve_subscription", return_value=sub),
        patch(_ORG_SVC) as MockOrgSvc,
    ):
        org_instance = _org_service_mock(org)
        MockOrgSvc.return_value = org_instance

        await svc.apply_subscription_event(event)

    kwargs = svc._subscriptions.upsert.await_args.kwargs
    assert kwargs["status"] == "active"
    org_instance.set_plan_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_subscription_event_resumed_during_trial_sets_status_trialing() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    sub = _fake_subscription(
        sub_id="sub_1",
        customer_id="cus_1",
        status="trialing",
        price_id="price_gold_m",
        trial_end=1_800_000_000,
    )
    event = _fake_event("customer.subscription.resumed", SimpleNamespace(id="sub_1"))

    with (
        patch("app.integrations.stripe.retrieve_subscription", return_value=sub),
        patch(_ORG_SVC) as MockOrgSvc,
    ):
        org_instance = _org_service_mock(org)
        MockOrgSvc.return_value = org_instance

        await svc.apply_subscription_event(event)

    kwargs = svc._subscriptions.upsert.await_args.kwargs
    assert kwargs["status"] == "trialing"
    assert kwargs["trial_end"] is not None
    org_instance.set_plan_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_subscription_event_deleted_sets_canceled_and_downgrades_org() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    sub = _fake_subscription(
        sub_id="sub_1", customer_id="cus_1", status="canceled", price_id="price_gold_m"
    )
    event = _fake_event("customer.subscription.deleted", SimpleNamespace(id="sub_1"))

    with (
        patch("app.integrations.stripe.retrieve_subscription", return_value=sub),
        patch(_ORG_SVC) as MockOrgSvc,
    ):
        org_instance = _org_service_mock(org)
        MockOrgSvc.return_value = org_instance

        await svc.apply_subscription_event(event)

    kwargs = svc._subscriptions.upsert.await_args.kwargs
    assert kwargs["status"] == "canceled"
    org_instance.set_plan_id.assert_awaited_once_with(org_id, "free")


@pytest.mark.asyncio
async def test_apply_subscription_event_unknown_customer_skips_write() -> None:
    svc = _service()
    sub = _fake_subscription(
        sub_id="sub_1", customer_id="cus_missing", status="active", price_id="price_gold_m"
    )
    event = _fake_event("customer.subscription.updated", SimpleNamespace(id="sub_1"))

    with (
        patch("app.integrations.stripe.retrieve_subscription", return_value=sub),
        patch(_ORG_SVC) as MockOrgSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(None)

        await svc.apply_subscription_event(event)

    svc._subscriptions.upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_subscription_event_unknown_price_skips_write() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    sub = _fake_subscription(
        sub_id="sub_1", customer_id="cus_1", status="active", price_id="price_unrecognized"
    )
    event = _fake_event("customer.subscription.created", SimpleNamespace(id="sub_1"))

    with (
        patch("app.integrations.stripe.retrieve_subscription", return_value=sub),
        patch(_ORG_SVC) as MockOrgSvc,
    ):
        org_instance = _org_service_mock(org)
        MockOrgSvc.return_value = org_instance

        await svc.apply_subscription_event(event)

    svc._subscriptions.upsert.assert_not_awaited()
    org_instance.set_plan_id.assert_not_awaited()


# ===========================================================================
# apply_invoice_event
# ===========================================================================


@pytest.mark.asyncio
async def test_apply_invoice_event_paid_upserts_status_paid() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    invoice = _fake_invoice(invoice_id="in_1", customer_id="cus_1")
    event = _fake_event("invoice.paid", invoice)

    with patch(_ORG_SVC) as MockOrgSvc:
        MockOrgSvc.return_value = _org_service_mock(org)
        await svc.apply_invoice_event(event)

    svc._invoices.upsert.assert_awaited_once()
    kwargs = svc._invoices.upsert.await_args.kwargs
    assert kwargs["organization_id"] == org_id
    assert kwargs["stripe_invoice_id"] == "in_1"
    assert kwargs["status"] == "paid"
    assert kwargs["paid_at"] is not None
    assert kwargs["amount_cents"] == 2900
    assert kwargs["currency"] == "USD"
    svc._subscriptions.upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_invoice_event_payment_failed_marks_invoice_and_subscription() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    invoice = _fake_invoice(invoice_id="in_2", customer_id="cus_1", subscription="sub_1")
    event = _fake_event("invoice.payment_failed", invoice)

    existing_sub = SimpleNamespace(
        organization_id=org_id,
        stripe_subscription_id="sub_1",
        stripe_customer_id="cus_1",
        plan_id="gold",
        cycle="monthly",
        status="active",
        current_period_start=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        current_period_end=datetime.datetime(2026, 2, 1, tzinfo=datetime.UTC),
        cancel_at_period_end=False,
        trial_end=None,
    )
    svc._subscriptions.get_by_stripe_id = AsyncMock(return_value=existing_sub)

    with patch(_ORG_SVC) as MockOrgSvc:
        MockOrgSvc.return_value = _org_service_mock(org)
        await svc.apply_invoice_event(event)

    invoice_kwargs = svc._invoices.upsert.await_args.kwargs
    assert invoice_kwargs["status"] == "failed"
    assert invoice_kwargs["paid_at"] is None

    svc._subscriptions.upsert.assert_awaited_once()
    sub_kwargs = svc._subscriptions.upsert.await_args.kwargs
    assert sub_kwargs["status"] == "past_due"
    assert sub_kwargs["stripe_subscription_id"] == "sub_1"
    assert sub_kwargs["plan_id"] == "gold"


@pytest.mark.asyncio
async def test_apply_invoice_event_unknown_customer_skips_write() -> None:
    svc = _service()
    invoice = _fake_invoice(invoice_id="in_3", customer_id="cus_missing")
    event = _fake_event("invoice.paid", invoice)

    with patch(_ORG_SVC) as MockOrgSvc:
        MockOrgSvc.return_value = _org_service_mock(None)
        await svc.apply_invoice_event(event)

    svc._invoices.upsert.assert_not_awaited()


# ===========================================================================
# apply_payment_method_event
# ===========================================================================


@pytest.mark.asyncio
async def test_apply_payment_method_event_upserts_billing_method() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, stripe_customer_id="cus_1")
    pm = _fake_payment_method(pm_id="pm_1", customer_id="cus_1")
    event = _fake_event("payment_method.attached", pm)

    with patch(_ORG_SVC) as MockOrgSvc:
        MockOrgSvc.return_value = _org_service_mock(org)
        await svc.apply_payment_method_event(event)

    svc._billing_methods.upsert.assert_awaited_once()
    kwargs = svc._billing_methods.upsert.await_args.kwargs
    assert kwargs["organization_id"] == org_id
    assert kwargs["stripe_payment_method_id"] == "pm_1"
    assert kwargs["brand"] == "visa"
    assert kwargs["last4"] == "4242"
    assert kwargs["exp_month"] == 1
    assert kwargs["exp_year"] == 2030


@pytest.mark.asyncio
async def test_apply_payment_method_event_unknown_customer_skips_write() -> None:
    svc = _service()
    pm = _fake_payment_method(pm_id="pm_2", customer_id="cus_missing")
    event = _fake_event("payment_method.attached", pm)

    with patch(_ORG_SVC) as MockOrgSvc:
        MockOrgSvc.return_value = _org_service_mock(None)
        await svc.apply_payment_method_event(event)

    svc._billing_methods.upsert.assert_not_awaited()
