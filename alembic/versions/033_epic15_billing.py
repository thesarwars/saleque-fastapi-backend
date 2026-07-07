"""EPIC-15: subscriptions, billing_methods, invoices tables for Stripe billing.

Revision ID: 033_epic15_billing
Revises: 032_split_full_name
Create Date: 2026-07-07

Design notes
------------
Table layout
    Three org-scoped tables mirroring dev-docs-main/specs/schemas/
    {subscriptions,billing_methods,invoices}.md exactly. All status/enum-ish
    columns (plan_id, cycle, status) are plain TEXT with app-level
    allow-lists — no Postgres CHECK constraints or ENUM types, per this
    project's convention (see e.g. 023_epic18_csv_jobs.py).

RLS policy
    Uses the canonical bypass-disjunct form (mirrored from
    023_epic18_csv_jobs.py) but scoped by ``organization_id`` rather than
    ``workspace_id`` — billing is an organization-level concern, not a
    per-workspace one. ENABLE + FORCE ROW LEVEL SECURITY on all three
    tables so the policy is enforced even for the table-owner role.

Downgrade
    For each table: drop policy, NO FORCE, drop indexes, drop table —
    mirrors 023's downgrade ordering.

organizations
    Unchanged. ``plan_id`` and ``stripe_customer_id`` already exist there
    (002_epic02_orgs_workspaces_invites.py) and are not touched here.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "033_epic15_billing"
down_revision: str | None = "032_split_full_name"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID7 = sa.text("uuidv7()")


def _bypass() -> str:
    return "current_setting('app.rls_bypass', true) = 'true'"


def _org_policy(table: str, policy: str, bypass: str) -> str:
    return f"""
        CREATE POLICY {policy} ON {table}
            USING (
                {bypass}
                OR organization_id = current_setting('app.organization_id', true)::uuid
            )
        """


def upgrade() -> None:
    bypass = _bypass()

    # ------------------------------------------------------------------
    # subscriptions
    # ------------------------------------------------------------------
    op.create_table(
        "subscriptions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=_UUID7,
            nullable=False,
        ),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stripe_subscription_id", sa.Text(), nullable=False),
        sa.Column("stripe_customer_id", sa.Text(), nullable=False),
        sa.Column("plan_id", sa.Text(), nullable=False),
        sa.Column("cycle", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "current_period_start", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "cancel_at_period_end",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
        sa.Column("trial_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_index(
        "uq_subscriptions_organization_id",
        "subscriptions",
        ["organization_id"],
        unique=True,
    )
    op.create_index(
        "uq_subscriptions_stripe_subscription_id",
        "subscriptions",
        ["stripe_subscription_id"],
        unique=True,
    )
    op.create_index("ix_subscriptions_status", "subscriptions", ["status"])

    op.execute("ALTER TABLE subscriptions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE subscriptions FORCE ROW LEVEL SECURITY")
    op.execute(_org_policy("subscriptions", "subscriptions_organization_access", bypass))

    # ------------------------------------------------------------------
    # billing_methods
    # ------------------------------------------------------------------
    op.create_table(
        "billing_methods",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=_UUID7,
            nullable=False,
        ),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stripe_payment_method_id", sa.Text(), nullable=False),
        sa.Column("brand", sa.Text(), nullable=False),
        sa.Column("last4", sa.Text(), nullable=False),
        sa.Column("exp_month", sa.SmallInteger(), nullable=False),
        sa.Column("exp_year", sa.SmallInteger(), nullable=False),
        sa.Column(
            "is_primary", sa.Boolean(), nullable=False, server_default="false"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        # Soft-delete only — bare column, no SoftDelete mixin, no purged_at.
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_index(
        "uq_billing_methods_stripe_payment_method_id",
        "billing_methods",
        ["stripe_payment_method_id"],
        unique=True,
    )
    op.create_index(
        "ix_billing_methods_org_deleted",
        "billing_methods",
        ["organization_id", "deleted_at"],
    )
    # Partial unique: at most one primary, non-deleted payment method per org.
    op.create_index(
        "uq_billing_methods_org_primary_active",
        "billing_methods",
        ["organization_id"],
        unique=True,
        postgresql_where=sa.text("is_primary AND deleted_at IS NULL"),
    )

    op.execute("ALTER TABLE billing_methods ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE billing_methods FORCE ROW LEVEL SECURITY")
    op.execute(
        _org_policy("billing_methods", "billing_methods_organization_access", bypass)
    )

    # ------------------------------------------------------------------
    # invoices
    # ------------------------------------------------------------------
    op.create_table(
        "invoices",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=_UUID7,
            nullable=False,
        ),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stripe_invoice_id", sa.Text(), nullable=False),
        sa.Column("invoice_number", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column(
            "currency", sa.Text(), nullable=False, server_default="'USD'"
        ),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pdf_url", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_index(
        "uq_invoices_stripe_invoice_id",
        "invoices",
        ["stripe_invoice_id"],
        unique=True,
    )
    op.create_index(
        "ix_invoices_org_issued_at",
        "invoices",
        ["organization_id", sa.text("issued_at DESC")],
    )
    op.create_index("ix_invoices_status", "invoices", ["status"])

    op.execute("ALTER TABLE invoices ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE invoices FORCE ROW LEVEL SECURITY")
    op.execute(_org_policy("invoices", "invoices_organization_access", bypass))


def downgrade() -> None:
    # ------------------------------------------------------------------
    # invoices
    # ------------------------------------------------------------------
    op.execute("DROP POLICY IF EXISTS invoices_organization_access ON invoices")
    op.execute("ALTER TABLE invoices NO FORCE ROW LEVEL SECURITY")
    op.drop_index("ix_invoices_status", table_name="invoices")
    op.drop_index("ix_invoices_org_issued_at", table_name="invoices")
    op.drop_index("uq_invoices_stripe_invoice_id", table_name="invoices")
    op.drop_table("invoices")

    # ------------------------------------------------------------------
    # billing_methods
    # ------------------------------------------------------------------
    op.execute(
        "DROP POLICY IF EXISTS billing_methods_organization_access ON billing_methods"
    )
    op.execute("ALTER TABLE billing_methods NO FORCE ROW LEVEL SECURITY")
    op.drop_index(
        "uq_billing_methods_org_primary_active", table_name="billing_methods"
    )
    op.drop_index("ix_billing_methods_org_deleted", table_name="billing_methods")
    op.drop_index(
        "uq_billing_methods_stripe_payment_method_id", table_name="billing_methods"
    )
    op.drop_table("billing_methods")

    # ------------------------------------------------------------------
    # subscriptions
    # ------------------------------------------------------------------
    op.execute(
        "DROP POLICY IF EXISTS subscriptions_organization_access ON subscriptions"
    )
    op.execute("ALTER TABLE subscriptions NO FORCE ROW LEVEL SECURITY")
    op.drop_index("ix_subscriptions_status", table_name="subscriptions")
    op.drop_index(
        "uq_subscriptions_stripe_subscription_id", table_name="subscriptions"
    )
    op.drop_index("uq_subscriptions_organization_id", table_name="subscriptions")
    op.drop_table("subscriptions")
