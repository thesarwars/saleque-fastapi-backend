"""Unit tests for CreditService — EPIC-15 (STORY-057).

All DB/Stripe calls are mocked — no real DB, no real Stripe network calls.
Repositories are monkeypatched directly on the service instance (mirrors
``tests/unit/modules/subscription/test_service.py``); the Stripe checkout
call is patched on the ``app.integrations.stripe`` MODULE (the single mock
seam), never on a locally-imported name.

Test inventory
---------------
- get_or_create_balance: returns the existing row unchanged when one exists;
  lazily creates with settings-derived monthly_free_total + the org's
  subscription current_period_end when a subscription exists, else
  now() + 30 days.
- get_credit_summary: maps a CreditBalance row 1:1 onto CreditSummaryOut.
- get_pack_catalog: returns exactly the 3 (100/500/1000) offerings sourced
  from settings, with currency derived from the org (falls back to "USD").
- create_credit_pack_checkout: resolves the configured Stripe price for the
  pack, calls Stripe with mode=payment metadata, unknown pack raises
  ValueError.
- grant_pack: first call appends a ledger row + increments
  additional_credits_total; a replayed call with the SAME reason is a
  no-op (idempotent) — no second ledger append, no second increment.
- set_auto_recharge: ensures the balance row exists, persists both fields,
  returns the mapped summary.
- is_low_credit: below/at/above the configured threshold; zero-total edge
  case.
"""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

import pytest
from app.core.config import Settings
from app.modules.subscription.credit_service import CreditService
from app.modules.subscription.models import CreditBalance


@dataclass
class FakeOrg:
    """Minimal stand-in satisfying the module's structural ``_OrgLike``."""

    id: uuid.UUID
    name: str = "Acme Inc"
    stripe_customer_id: str | None = "cus_existing"
    default_currency: str = "USD"


def _settings() -> Settings:
    return Settings(
        STRIPE_PRICE_PACK_100="price_pack_100",
        STRIPE_PRICE_PACK_500="price_pack_500",
        STRIPE_PRICE_PACK_1000="price_pack_1000",
        PACK_PRICE_100_CENTS=1000,
        PACK_PRICE_500_CENTS=4500,
        PACK_PRICE_1000_CENTS=8000,
        CREDIT_MONTHLY_FREE_TOTAL=600,
        CREDIT_LOW_THRESHOLD_PCT=80,
    )


def _service() -> CreditService:
    svc = CreditService(AsyncMock(), settings=_settings())
    svc._balances = AsyncMock()
    svc._ledger = AsyncMock()
    svc._subscriptions = AsyncMock()
    return svc


def _fake_balance(
    *,
    organization_id: uuid.UUID,
    monthly_free_total: int = 600,
    monthly_free_used: int = 0,
    additional_credits_total: int = 0,
    additional_credits_used: int = 0,
    auto_recharge_enabled: bool = False,
    auto_recharge_pack_size: int | None = None,
    cycle_reset_at: datetime.datetime | None = None,
) -> CreditBalance:
    return CreditBalance(
        organization_id=organization_id,
        monthly_free_total=monthly_free_total,
        monthly_free_used=monthly_free_used,
        additional_credits_total=additional_credits_total,
        additional_credits_used=additional_credits_used,
        auto_recharge_enabled=auto_recharge_enabled,
        auto_recharge_pack_size=auto_recharge_pack_size,
        cycle_reset_at=cycle_reset_at or datetime.datetime(2026, 8, 1, tzinfo=datetime.UTC),
        updated_at=datetime.datetime(2026, 7, 1, tzinfo=datetime.UTC),
    )


# ===========================================================================
# get_or_create_balance
# ===========================================================================


@pytest.mark.asyncio
async def test_get_or_create_balance_returns_existing_without_creating() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7())
    existing = _fake_balance(organization_id=org.id)
    svc._balances.get = AsyncMock(return_value=existing)

    result = await svc.get_or_create_balance(org)

    assert result is existing
    svc._balances.create_if_missing.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_or_create_balance_creates_with_subscription_period_end() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7())
    period_end = datetime.datetime(2026, 9, 15, tzinfo=datetime.UTC)
    svc._balances.get = AsyncMock(return_value=None)
    svc._subscriptions.get_by_org = AsyncMock(
        return_value=type("_S", (), {"current_period_end": period_end})()
    )
    created = _fake_balance(organization_id=org.id, cycle_reset_at=period_end)
    svc._balances.create_if_missing = AsyncMock(return_value=created)

    result = await svc.get_or_create_balance(org)

    assert result is created
    svc._balances.create_if_missing.assert_awaited_once_with(
        organization_id=org.id, monthly_free_total=600, cycle_reset_at=period_end
    )


@pytest.mark.asyncio
async def test_get_or_create_balance_creates_with_default_cycle_when_no_subscription() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7())
    svc._balances.get = AsyncMock(return_value=None)
    svc._subscriptions.get_by_org = AsyncMock(return_value=None)
    created = _fake_balance(organization_id=org.id)
    svc._balances.create_if_missing = AsyncMock(return_value=created)

    before = datetime.datetime.now(datetime.UTC)
    result = await svc.get_or_create_balance(org)
    after = datetime.datetime.now(datetime.UTC)

    assert result is created
    kwargs = svc._balances.create_if_missing.await_args.kwargs
    assert kwargs["organization_id"] == org.id
    assert kwargs["monthly_free_total"] == 600
    cycle_reset_at = kwargs["cycle_reset_at"]
    assert before + datetime.timedelta(days=29) < cycle_reset_at < after + datetime.timedelta(
        days=31
    )


# ===========================================================================
# get_credit_summary
# ===========================================================================


@pytest.mark.asyncio
async def test_get_credit_summary_maps_balance_fields() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7())
    balance = _fake_balance(
        organization_id=org.id,
        monthly_free_total=600,
        monthly_free_used=120,
        additional_credits_total=500,
        additional_credits_used=50,
        auto_recharge_enabled=True,
        auto_recharge_pack_size=500,
    )
    svc._balances.get = AsyncMock(return_value=balance)

    result = await svc.get_credit_summary(org)

    assert result.monthly_free_total == 600
    assert result.monthly_free_used == 120
    assert result.additional_credits_total == 500
    assert result.additional_credits_used == 50
    assert result.auto_recharge_enabled is True
    assert result.auto_recharge_pack_size == 500
    assert result.cycle_reset_at == balance.cycle_reset_at


# ===========================================================================
# get_pack_catalog
# ===========================================================================


@pytest.mark.asyncio
async def test_get_pack_catalog_returns_three_packs_from_settings() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7(), default_currency="USD")

    result = await svc.get_pack_catalog(org)

    pairs = {item.pack: item.price_cents for item in result.packs}
    assert pairs == {100: 1000, 500: 4500, 1000: 8000}
    assert all(item.credits == item.pack for item in result.packs)
    assert all(item.currency == "USD" for item in result.packs)


@pytest.mark.asyncio
async def test_get_pack_catalog_currency_defaults_to_usd() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7(), default_currency="")

    result = await svc.get_pack_catalog(org)

    assert all(item.currency == "USD" for item in result.packs)


# ===========================================================================
# create_credit_pack_checkout
# ===========================================================================


@pytest.mark.asyncio
async def test_create_credit_pack_checkout_resolves_price_and_calls_stripe() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7(), stripe_customer_id="cus_1")

    with patch(
        "app.integrations.stripe.create_credit_pack_checkout_session",
        return_value="https://checkout.stripe.com/credits",
    ) as mock_checkout:
        url = await svc.create_credit_pack_checkout(
            org,
            pack=500,
            success_url="https://app.example/success",
            cancel_url="https://app.example/cancel",
        )

    assert url == "https://checkout.stripe.com/credits"
    mock_checkout.assert_called_once_with(
        "cus_1",
        "price_pack_500",
        "https://app.example/success",
        "https://app.example/cancel",
        {
            "kind": "credit_pack",
            "organization_id": str(org.id),
            "pack": "500",
            "credits": "500",
        },
    )


@pytest.mark.asyncio
async def test_create_credit_pack_checkout_unknown_pack_raises() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7(), stripe_customer_id="cus_1")

    with pytest.raises(ValueError):
        await svc.create_credit_pack_checkout(
            org, pack=250, success_url="https://x", cancel_url="https://y"
        )


# ===========================================================================
# grant_pack — idempotency
# ===========================================================================


@pytest.mark.asyncio
async def test_grant_pack_first_call_appends_ledger_and_increments_balance() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7())
    balance = _fake_balance(organization_id=org.id)
    incremented = _fake_balance(organization_id=org.id, additional_credits_total=100)
    svc._balances.get = AsyncMock(return_value=balance)
    svc._ledger.get_by_reason = AsyncMock(return_value=None)
    svc._balances.increment_additional_total = AsyncMock(return_value=incremented)

    result = await svc.grant_pack(org, 100, reason="stripe_checkout_session:cs_1")

    svc._ledger.append.assert_awaited_once_with(
        organization_id=org.id,
        kind="grant_pack",
        delta=100,
        bucket="additional",
        reason="stripe_checkout_session:cs_1",
        invoice_id=None,
        created_by=None,
    )
    svc._balances.increment_additional_total.assert_awaited_once_with(org.id, 100)
    assert result is incremented


@pytest.mark.asyncio
async def test_grant_pack_replayed_reason_is_a_noop() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7())
    balance = _fake_balance(organization_id=org.id, additional_credits_total=100)
    svc._balances.get = AsyncMock(return_value=balance)
    existing_ledger_row = AsyncMock()
    svc._ledger.get_by_reason = AsyncMock(return_value=existing_ledger_row)

    result = await svc.grant_pack(org, 100, reason="stripe_checkout_session:cs_1")

    svc._ledger.append.assert_not_awaited()
    svc._balances.increment_additional_total.assert_not_awaited()
    assert result is balance


# ===========================================================================
# set_auto_recharge
# ===========================================================================


@pytest.mark.asyncio
async def test_set_auto_recharge_ensures_balance_exists_and_persists() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7())
    existing = _fake_balance(organization_id=org.id)
    svc._balances.get = AsyncMock(return_value=existing)
    updated = _fake_balance(
        organization_id=org.id, auto_recharge_enabled=True, auto_recharge_pack_size=500
    )
    svc._balances.set_auto_recharge = AsyncMock(return_value=updated)

    result = await svc.set_auto_recharge(org, enabled=True, pack_size=500)

    svc._balances.set_auto_recharge.assert_awaited_once_with(org.id, enabled=True, pack_size=500)
    assert result.auto_recharge_enabled is True
    assert result.auto_recharge_pack_size == 500


@pytest.mark.asyncio
async def test_set_auto_recharge_disable_persists_none_pack_size() -> None:
    svc = _service()
    org = FakeOrg(id=uuid.uuid7())
    existing = _fake_balance(
        organization_id=org.id, auto_recharge_enabled=True, auto_recharge_pack_size=500
    )
    svc._balances.get = AsyncMock(return_value=existing)
    updated = _fake_balance(organization_id=org.id, auto_recharge_enabled=False)
    svc._balances.set_auto_recharge = AsyncMock(return_value=updated)

    result = await svc.set_auto_recharge(org, enabled=False, pack_size=None)

    svc._balances.set_auto_recharge.assert_awaited_once_with(org.id, enabled=False, pack_size=None)
    assert result.auto_recharge_enabled is False


# ===========================================================================
# is_low_credit
# ===========================================================================


def test_is_low_credit_below_threshold_false() -> None:
    svc = _service()
    balance = _fake_balance(
        organization_id=uuid.uuid7(),
        monthly_free_total=600,
        monthly_free_used=100,
        additional_credits_total=0,
        additional_credits_used=0,
    )
    assert svc.is_low_credit(balance) is False


def test_is_low_credit_at_threshold_true() -> None:
    svc = _service()
    balance = _fake_balance(
        organization_id=uuid.uuid7(),
        monthly_free_total=100,
        monthly_free_used=80,
        additional_credits_total=0,
        additional_credits_used=0,
    )
    assert svc.is_low_credit(balance) is True


def test_is_low_credit_above_threshold_true() -> None:
    svc = _service()
    balance = _fake_balance(
        organization_id=uuid.uuid7(),
        monthly_free_total=100,
        monthly_free_used=95,
        additional_credits_total=0,
        additional_credits_used=0,
    )
    assert svc.is_low_credit(balance) is True


def test_is_low_credit_zero_total_no_usage_false() -> None:
    svc = _service()
    balance = _fake_balance(
        organization_id=uuid.uuid7(),
        monthly_free_total=0,
        monthly_free_used=0,
        additional_credits_total=0,
        additional_credits_used=0,
    )
    assert svc.is_low_credit(balance) is False
