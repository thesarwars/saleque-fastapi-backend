"""ORM models for the subscription module — EPIC-15 (STORY-056).

Three org-scoped tables mirroring migration ``033_epic15_billing`` and
``dev-docs-main/specs/schemas/{subscriptions,billing_methods,invoices}.md``
1:1. All three are org-scoped only (no ``workspace_id`` — billing is an
organization-level concern) — they use ``UUIDPrimaryKey`` + ``Timestamped``
only, never ``Tenanted`` (adds workspace_id) or ``SoftDelete`` (adds
purged_at / trash-listing semantics that do not apply to billing mirrors).

Modular-monolith boundary
--------------------------
This module may only touch its own three tables. It never imports
``app.modules.organization.models`` — cross-module organization reads/writes
go exclusively through ``OrganizationService`` (see ``service.py``).
``organization_id`` here is a plain UUID column with a DB-level foreign key
(added by the migration); there is no ORM-level ``relationship()`` to
``Organization``.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, SmallInteger, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import Timestamped, UUIDPrimaryKey


class Subscription(Base, UUIDPrimaryKey, Timestamped):
    """Stripe subscription state mirrored locally — one row per paying org."""

    __tablename__ = "subscriptions"
    __table_args__ = (
        Index("uq_subscriptions_organization_id", "organization_id", unique=True),
        Index(
            "uq_subscriptions_stripe_subscription_id",
            "stripe_subscription_id",
            unique=True,
        ),
        Index("ix_subscriptions_status", "status"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    stripe_subscription_id: Mapped[str] = mapped_column(Text, nullable=False)
    stripe_customer_id: Mapped[str] = mapped_column(Text, nullable=False)
    plan_id: Mapped[str] = mapped_column(Text, nullable=False)
    cycle: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    current_period_start: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    current_period_end: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    cancel_at_period_end: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    trial_end: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class BillingMethod(Base, UUIDPrimaryKey, Timestamped):
    """A Stripe payment method mirrored locally for display."""

    __tablename__ = "billing_methods"
    __table_args__ = (
        Index(
            "uq_billing_methods_stripe_payment_method_id",
            "stripe_payment_method_id",
            unique=True,
        ),
        Index("ix_billing_methods_org_deleted", "organization_id", "deleted_at"),
        # Physical index (migration) is a partial unique on
        # (organization_id) WHERE is_primary AND deleted_at IS NULL — the
        # WHERE predicate is DB-only metadata; not re-declared here (mirrors
        # the calendar module's ORM/migration split for partial indexes).
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    stripe_payment_method_id: Mapped[str] = mapped_column(Text, nullable=False)
    brand: Mapped[str] = mapped_column(Text, nullable=False)
    last4: Mapped[str] = mapped_column(Text, nullable=False)
    exp_month: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    exp_year: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Bare soft-delete column — no SoftDelete mixin (no purged_at; this is a
    # billing mirror row, not a trash-listed record).
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class Invoice(Base, UUIDPrimaryKey, Timestamped):
    """A Stripe invoice mirrored for the Billing page invoice list."""

    __tablename__ = "invoices"
    __table_args__ = (
        Index("uq_invoices_stripe_invoice_id", "stripe_invoice_id", unique=True),
        Index("ix_invoices_org_issued_at", "organization_id", "issued_at"),
        Index("ix_invoices_status", "status"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    stripe_invoice_id: Mapped[str] = mapped_column(Text, nullable=False)
    invoice_number: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(Text, nullable=False, default="USD")
    status: Mapped[str] = mapped_column(Text, nullable=False)
    issued_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    paid_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pdf_url: Mapped[str | None] = mapped_column(Text, nullable=True)
