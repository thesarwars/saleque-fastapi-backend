"""Subscription module repositories — EPIC-15 (STORY-056).

One repository class per table (mirrors the module's one-repo-per-table
convention — see ``app.modules.attachment.repository`` /
``app.modules.notification.repository`` / ``app.modules.calendar.repository``).

All three tables are org-scoped only; the session-level RLS GUC
(``app.organization_id``) enforces isolation for normal (non-bypass)
sessions — every method here ALSO takes ``organization_id`` explicitly where
relevant, matching the project's defence-in-depth convention.

Idempotency: writes driven by Stripe webhooks use PostgreSQL
``INSERT ... ON CONFLICT ... DO UPDATE`` keyed on the table's
``stripe_*_id`` unique constraint, so a replayed webhook event is a no-op
write to the SAME row rather than a duplicate insert (mirrors
``app.modules.calendar.repository``'s upsert style).

Modular-monolith boundary: this module never imports
``app.modules.organization.models`` / ``OrganizationRepository`` — see
``service.py`` for the only sanctioned cross-module path
(``OrganizationService``).
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.uuid import generate_uuid7
from app.modules.subscription.models import BillingMethod, Invoice, Subscription


class SubscriptionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_org(self, organization_id: uuid.UUID) -> Subscription | None:
        result = await self._session.execute(
            select(Subscription).where(Subscription.organization_id == organization_id)
        )
        return result.scalar_one_or_none()

    async def get_by_stripe_id(
        self, stripe_subscription_id: str
    ) -> Subscription | None:
        result = await self._session.execute(
            select(Subscription).where(
                Subscription.stripe_subscription_id == stripe_subscription_id
            )
        )
        return result.scalar_one_or_none()

    async def upsert(
        self,
        *,
        organization_id: uuid.UUID,
        stripe_subscription_id: str,
        stripe_customer_id: str,
        plan_id: str,
        cycle: str,
        status: str,
        current_period_start: datetime.datetime,
        current_period_end: datetime.datetime,
        cancel_at_period_end: bool,
        trial_end: datetime.datetime | None,
    ) -> Subscription:
        """Insert or update the org's subscription row.

        ON CONFLICT target: the unique index on ``stripe_subscription_id`` —
        used by the webhook handler so a replayed
        ``customer.subscription.*`` event updates the existing row rather
        than violating the unique constraint.
        """
        now = datetime.datetime.now(datetime.UTC)
        values: dict[str, Any] = {
            "id": generate_uuid7(),
            "organization_id": organization_id,
            "stripe_subscription_id": stripe_subscription_id,
            "stripe_customer_id": stripe_customer_id,
            "plan_id": plan_id,
            "cycle": cycle,
            "status": status,
            "current_period_start": current_period_start,
            "current_period_end": current_period_end,
            "cancel_at_period_end": cancel_at_period_end,
            "trial_end": trial_end,
            "created_at": now,
            "updated_at": now,
        }
        update_cols = {
            k: v
            for k, v in values.items()
            if k not in ("id", "organization_id", "stripe_subscription_id", "created_at")
        }
        stmt = (
            pg_insert(Subscription)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[Subscription.stripe_subscription_id],
                set_=update_cols,
            )
            .returning(Subscription)
        )
        result = await self._session.execute(
            stmt, execution_options={"populate_existing": True}
        )
        row = result.scalar_one()
        await self._session.flush()
        return row


class InvoiceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_org(self, organization_id: uuid.UUID) -> list[Invoice]:
        result = await self._session.execute(
            select(Invoice)
            .where(Invoice.organization_id == organization_id)
            .order_by(Invoice.issued_at.desc())
        )
        return list(result.scalars().all())

    async def get_by_stripe_id(self, stripe_invoice_id: str) -> Invoice | None:
        result = await self._session.execute(
            select(Invoice).where(Invoice.stripe_invoice_id == stripe_invoice_id)
        )
        return result.scalar_one_or_none()

    async def upsert(
        self,
        *,
        organization_id: uuid.UUID,
        stripe_invoice_id: str,
        invoice_number: str,
        description: str | None,
        amount_cents: int,
        currency: str,
        status: str,
        issued_at: datetime.datetime,
        paid_at: datetime.datetime | None,
        pdf_url: str | None,
    ) -> Invoice:
        """Insert or update an invoice row.

        ON CONFLICT target: the unique index on ``stripe_invoice_id`` — used
        by the webhook handler so a replayed ``invoice.*`` event updates the
        existing row rather than violating the unique constraint.
        """
        now = datetime.datetime.now(datetime.UTC)
        values: dict[str, Any] = {
            "id": generate_uuid7(),
            "organization_id": organization_id,
            "stripe_invoice_id": stripe_invoice_id,
            "invoice_number": invoice_number,
            "description": description,
            "amount_cents": amount_cents,
            "currency": currency,
            "status": status,
            "issued_at": issued_at,
            "paid_at": paid_at,
            "pdf_url": pdf_url,
            "created_at": now,
            "updated_at": now,
        }
        update_cols = {
            k: v
            for k, v in values.items()
            if k not in ("id", "organization_id", "stripe_invoice_id", "created_at")
        }
        stmt = (
            pg_insert(Invoice)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[Invoice.stripe_invoice_id],
                set_=update_cols,
            )
            .returning(Invoice)
        )
        result = await self._session.execute(
            stmt, execution_options={"populate_existing": True}
        )
        row = result.scalar_one()
        await self._session.flush()
        return row


class BillingMethodRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_for_org(self, organization_id: uuid.UUID) -> list[BillingMethod]:
        result = await self._session.execute(
            select(BillingMethod).where(
                BillingMethod.organization_id == organization_id,
                BillingMethod.deleted_at.is_(None),
            )
        )
        return list(result.scalars().all())

    async def get_by_stripe_id(
        self, stripe_payment_method_id: str
    ) -> BillingMethod | None:
        result = await self._session.execute(
            select(BillingMethod).where(
                BillingMethod.stripe_payment_method_id == stripe_payment_method_id
            )
        )
        return result.scalar_one_or_none()

    async def upsert(
        self,
        *,
        organization_id: uuid.UUID,
        stripe_payment_method_id: str,
        brand: str,
        last4: str,
        exp_month: int,
        exp_year: int,
        is_primary: bool,
        deleted_at: datetime.datetime | None = None,
    ) -> BillingMethod:
        """Insert or update a billing method row.

        ON CONFLICT target: the unique index on
        ``stripe_payment_method_id`` — used by the webhook handler so a
        replayed ``payment_method.*`` / ``setup_intent.succeeded`` event
        updates the existing row rather than violating the unique
        constraint.
        """
        now = datetime.datetime.now(datetime.UTC)
        values: dict[str, Any] = {
            "id": generate_uuid7(),
            "organization_id": organization_id,
            "stripe_payment_method_id": stripe_payment_method_id,
            "brand": brand,
            "last4": last4,
            "exp_month": exp_month,
            "exp_year": exp_year,
            "is_primary": is_primary,
            "deleted_at": deleted_at,
            "created_at": now,
            "updated_at": now,
        }
        update_cols = {
            k: v
            for k, v in values.items()
            if k
            not in ("id", "organization_id", "stripe_payment_method_id", "created_at")
        }
        stmt = (
            pg_insert(BillingMethod)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[BillingMethod.stripe_payment_method_id],
                set_=update_cols,
            )
            .returning(BillingMethod)
        )
        result = await self._session.execute(
            stmt, execution_options={"populate_existing": True}
        )
        row = result.scalar_one()
        await self._session.flush()
        return row
