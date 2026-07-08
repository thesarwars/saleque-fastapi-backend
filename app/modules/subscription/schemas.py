"""Pydantic schemas for the subscription module — EPIC-15 (STORY-056, STORY-058)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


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
    """STORY-057 — not built; always null this story."""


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
