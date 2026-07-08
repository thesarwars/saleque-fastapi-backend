"""EPIC-15: credit_balances, credit_ledger tables for AI credit balance +
credit-pack purchase (STORY-057).

Revision ID: 035_epic15_credits
Revises: 034_drop_middle_name
Create Date: 2026-07-08

Design notes
------------
Tenancy
    ``dev-docs-main/specs/schemas/{credit_balances,credit_ledger}.md``
    scope both tables by ``workspace_id``. This codebase's billing tables
    (``subscriptions``/``billing_methods``/``invoices``, migration
    ``033_epic15_billing``) are organization-scoped instead — billing is an
    organization-level concern here, not a per-workspace one. To stay
    consistent with the rest of the billing module, both credit tables are
    scoped by ``organization_id`` the same way, with the identical RLS
    policy shape as 033.

Table layout
    ``credit_balances`` has NO surrogate ``id`` — ``organization_id`` IS the
    primary key (one cached row per org, per the schema doc). ``credit_ledger``
    has a uuidv7 ``id`` PK like every other table in this module. Both
    ``kind``/``bucket`` are plain TEXT with app-level allow-lists — no
    Postgres CHECK constraints or ENUM types, per this project's convention
    (see e.g. 023_epic18_csv_jobs.py / 033_epic15_billing.py).

    The schema doc's ``credit_ledger.ai_call_id`` column/index is
    intentionally omitted — ``ai_calls`` (EPIC-12, AI hub) does not exist
    yet in this codebase. A later migration can add it once that table
    lands.

RLS policy
    Uses the canonical bypass-disjunct form (mirrored from
    033_epic15_billing.py), scoped by ``organization_id``. ENABLE + FORCE
    ROW LEVEL SECURITY on both tables so the policy is enforced even for the
    table-owner role.

Downgrade
    For each table: drop policy, NO FORCE, drop indexes, drop table —
    mirrors 033's downgrade ordering.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "035_epic15_credits"
down_revision: str | None = "034_drop_middle_name"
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
    # credit_balances
    # ------------------------------------------------------------------
    op.create_table(
        "credit_balances",
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("monthly_free_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("monthly_free_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("additional_credits_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("additional_credits_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "auto_recharge_enabled", sa.Boolean(), nullable=False, server_default="false"
        ),
        sa.Column("auto_recharge_pack_size", sa.Integer(), nullable=True),
        sa.Column("cycle_reset_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.execute("ALTER TABLE credit_balances ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE credit_balances FORCE ROW LEVEL SECURITY")
    op.execute(_org_policy("credit_balances", "credit_balances_organization_access", bypass))

    # ------------------------------------------------------------------
    # credit_ledger
    # ------------------------------------------------------------------
    op.create_table(
        "credit_ledger",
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
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("bucket", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "invoice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("invoices.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_index(
        "ix_credit_ledger_org_created_at",
        "credit_ledger",
        ["organization_id", sa.text("created_at DESC")],
    )
    op.create_index("ix_credit_ledger_kind", "credit_ledger", ["kind"])

    op.execute("ALTER TABLE credit_ledger ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE credit_ledger FORCE ROW LEVEL SECURITY")
    op.execute(_org_policy("credit_ledger", "credit_ledger_organization_access", bypass))


def downgrade() -> None:
    # ------------------------------------------------------------------
    # credit_ledger
    # ------------------------------------------------------------------
    op.execute("DROP POLICY IF EXISTS credit_ledger_organization_access ON credit_ledger")
    op.execute("ALTER TABLE credit_ledger NO FORCE ROW LEVEL SECURITY")
    op.drop_index("ix_credit_ledger_kind", table_name="credit_ledger")
    op.drop_index("ix_credit_ledger_org_created_at", table_name="credit_ledger")
    op.drop_table("credit_ledger")

    # ------------------------------------------------------------------
    # credit_balances
    # ------------------------------------------------------------------
    op.execute("DROP POLICY IF EXISTS credit_balances_organization_access ON credit_balances")
    op.execute("ALTER TABLE credit_balances NO FORCE ROW LEVEL SECURITY")
    op.drop_table("credit_balances")
