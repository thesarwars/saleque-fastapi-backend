"""ORM models for the subscription module — EPIC-15 (STORY-056, STORY-057).

Five org-scoped tables mirroring migrations ``033_epic15_billing`` /
``035_epic15_credits`` and ``dev-docs-main/specs/schemas/
{subscriptions,billing_methods,invoices,credit_balances,credit_ledger}.md``
(the latter two adapted to this codebase's organization-scoped tenancy — see
``credit_balances``/``credit_ledger`` below). All five are org-scoped only
(no ``workspace_id`` — billing is an organization-level concern) — they use
``UUIDPrimaryKey`` + ``Timestamped`` only where the schema doc calls for both
``id`` and ``created_at``/``updated_at``; ``CreditBalance`` is a singleton
cache row keyed directly on ``organization_id`` (no surrogate ``id``, no
``created_at`` — matches ``credit_balances.md`` exactly). None of the five
use ``Tenanted`` (adds workspace_id) or ``SoftDelete`` (adds purged_at /
trash-listing semantics that do not apply to billing mirrors or an
append-only ledger).

Modular-monolith boundary
--------------------------
This module may only touch its own tables. It never imports
``app.modules.organization.models`` — cross-module organization reads/writes
go exclusively through ``OrganizationService`` (see ``service.py`` /
``credit_service.py``). ``organization_id`` here is a plain UUID column with
a DB-level foreign key (added by the migration); there is no ORM-level
``relationship()`` to ``Organization``.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    Text,
    func,
)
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
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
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
    issued_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    paid_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pdf_url: Mapped[str | None] = mapped_column(Text, nullable=True)


class CreditBalance(Base):
    """Cached AI-credit balance — one row per organization (STORY-057).

    Adapted from ``dev-docs-main/specs/schemas/credit_balances.md``: the
    schema doc's ``workspace_id`` PK is replaced with ``organization_id`` to
    match this codebase's organization-scoped billing tables (see the
    module docstring / migration design notes). No surrogate ``id`` and no
    ``created_at`` — a singleton cache row, matching the schema doc 1:1
    otherwise. Always derived from + reconcilable against ``credit_ledger``;
    never the source of truth on its own.
    """

    __tablename__ = "credit_balances"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    monthly_free_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    monthly_free_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    additional_credits_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    additional_credits_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    auto_recharge_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    auto_recharge_pack_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cycle_reset_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CreditLedger(Base, UUIDPrimaryKey):
    """Append-only ledger of AI credit movements (STORY-057).

    Adapted from ``dev-docs-main/specs/schemas/credit_ledger.md``:
    ``workspace_id`` -> ``organization_id`` (see module docstring). The
    schema doc's ``ai_call_id`` column/index is intentionally omitted here —
    ``ai_calls`` (EPIC-12, AI hub) does not exist yet in this codebase; it
    can be added by a later migration once that table lands. Never updated
    after insert; corrections are new rows (``refund``, ``admin_adjust``).
    """

    __tablename__ = "credit_ledger"
    __table_args__ = (
        # Physical index (migration) additionally orders created_at DESC —
        # DB-only metadata, mirrors invoices' ix_invoices_org_issued_at split.
        Index("ix_credit_ledger_org_created_at", "organization_id", "created_at"),
        Index("ix_credit_ledger_kind", "kind"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    bucket: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoices.id", ondelete="SET NULL"), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
