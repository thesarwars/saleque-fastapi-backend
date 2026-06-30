"""EPIC-26: web_push_subscriptions table for Web Push notification delivery.

Revision ID: 025_epic26_web_push_subscriptions
Revises: 024_purged_at_soft_delete
Create Date: 2026-06-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "025_epic26_web_push_subscriptions"
down_revision: str | None = "024_purged_at_soft_delete"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID7 = sa.text("uuidv7()")


def _uuid_pk() -> sa.Column:
    return sa.Column(
        "id",
        postgresql.UUID(as_uuid=True),
        server_default=_UUID7,
        nullable=False,
    )


def _bypass() -> str:
    return "current_setting('app.rls_bypass', true) = 'true'"


def upgrade() -> None:
    bypass = _bypass()

    op.create_table(
        "web_push_subscriptions",
        _uuid_pk(),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("endpoint", sa.Text(), nullable=False),
        sa.Column("p256dh", sa.Text(), nullable=False),
        sa.Column("auth", sa.Text(), nullable=False),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("endpoint", name="uq_web_push_subscriptions_endpoint"),
    )

    op.create_index(
        "ix_web_push_subscriptions_user_id",
        "web_push_subscriptions",
        ["user_id"],
    )

    # RLS — enable + force so the policy applies to the DB owner as well.
    op.execute("ALTER TABLE web_push_subscriptions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE web_push_subscriptions FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY web_push_subscriptions_user_access ON web_push_subscriptions
            FOR ALL
            USING (
                {bypass}
                OR user_id = current_setting('app.user_id', true)::uuid
            )
            WITH CHECK (
                {bypass}
                OR user_id = current_setting('app.user_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS web_push_subscriptions_user_access "
        "ON web_push_subscriptions"
    )
    op.drop_index(
        "ix_web_push_subscriptions_user_id",
        table_name="web_push_subscriptions",
    )
    op.drop_table("web_push_subscriptions")
