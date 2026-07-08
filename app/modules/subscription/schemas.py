"""Pydantic schemas for the subscription module — EPIC-15 (STORY-056, STORY-057, STORY-058)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

#: The only valid credit-pack sizes (pack size == credit count). Shared by
#: ``CreditCheckoutIn``/``AutoRechargeIn`` validation and by
#: ``credit_service.py``'s pack catalog / price lookups.
CREDIT_PACK_SIZES: tuple[int, ...] = (100, 500, 1000)


class CheckoutSubscriptionIn(BaseModel):
    plan_id: Literal["silver", "gold"]
    cycle: Literal["monthly", "yearly"]


class CheckoutUrlOut(BaseModel):
    url: str


class PortalUrlOut(BaseModel):
    url: str


class PlanSummaryOut(BaseModel):
    """The org's current plan, as shown on the Billing page's Plan Summary card.

    ``status`` is normally one of the ``subscriptions.status`` DB enum values
    (``trialing``, ``active``, ``past_due``, ``paused``, ``canceled``,
    ``expired``) but for an org with no subscription row it is the
    RESPONSE-ONLY sentinel ``"free"`` — that value is NOT a member of the
    ``subscriptions.status`` DB enum.
    """

    plan_id: str
    name: str
    price_cents: int
    currency: str = "USD"
    cycle: str | None
    status: str
    current_period_end: datetime | None
    cancel_at_period_end: bool
    trial_end: datetime | None


class BillingMethodOut(BaseModel):
    """Public representation of a billing_methods row."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    brand: str
    last4: str
    exp_month: int
    exp_year: int
    is_primary: bool


class InvoiceOut(BaseModel):
    """Public representation of an invoices row."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_number: str
    description: str | None
    amount_cents: int
    currency: str
    status: str
    issued_at: datetime
    paid_at: datetime | None
    pdf_url: str | None


class CreditSummaryOut(BaseModel):
    """The org's AI-credit balance, as shown on the Billing page (STORY-057).

    ``monthly_free_total - monthly_free_used + additional_credits_total -
    additional_credits_used`` is the remaining balance the topbar credit
    chip reads (per ``credit_balances.md``); this schema exposes the raw
    components rather than a pre-computed remainder so the frontend can
    render both buckets separately.
    """

    monthly_free_total: int
    monthly_free_used: int
    additional_credits_total: int
    additional_credits_used: int
    auto_recharge_enabled: bool
    auto_recharge_pack_size: int | None
    cycle_reset_at: datetime


class CreditPackOut(BaseModel):
    """A single purchasable credit-pack offering in the catalog (STORY-057)."""

    pack: int
    credits: int
    price_cents: int
    currency: str


class CreditPackCatalogOut(BaseModel):
    """Aggregate payload for ``GET /api/internal/billing/credit-packs``."""

    packs: list[CreditPackOut]


class AutoRechargeIn(BaseModel):
    """Body for ``PATCH /api/internal/billing/credits/auto-recharge``."""

    enabled: bool
    pack_size: int | None = None

    @model_validator(mode="after")
    def _validate_pack_size_when_enabled(self) -> AutoRechargeIn:
        if self.enabled and self.pack_size not in CREDIT_PACK_SIZES:
            raise ValueError(f"pack_size must be one of {CREDIT_PACK_SIZES} when enabled")
        return self


class CreditCheckoutIn(BaseModel):
    """Body for ``POST /api/internal/billing/checkout/credits``."""

    pack: int

    @field_validator("pack")
    @classmethod
    def _validate_pack(cls, value: int) -> int:
        if value not in CREDIT_PACK_SIZES:
            raise ValueError(f"pack must be one of {CREDIT_PACK_SIZES}")
        return value


class BillingSummaryOut(BaseModel):
    """Aggregate payload for ``GET /api/internal/billing/summary``."""

    plan: PlanSummaryOut
    methods: list[BillingMethodOut]
    invoices: list[InvoiceOut]
    credits: CreditSummaryOut | None = None


class PlanCatalogItemOut(BaseModel):
    """A single (plan_id, cycle) entry in the Upgrade dialog's plan catalog."""

    plan_id: str
    name: str
    cycle: str
    price_cents: int
    currency: str = "USD"


class PlanCatalogOut(BaseModel):
    """Aggregate payload for ``GET /api/internal/billing/plans``."""

    plans: list[PlanCatalogItemOut]
