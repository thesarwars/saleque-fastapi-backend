"""EPIC-11: Notifications module (notifications + notification_preferences + users.sms_opt_in).

Revision ID: 016_epic11_notifications
Revises: 015_epic09_select_to_single_select
Create Date: 2026-06-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "016_epic11_notifications"
down_revision: str | None = "015_epic09_select_to_single_select"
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

    # ------------------------------------------------------------------
    # notifications
    # ------------------------------------------------------------------
    op.create_table(
        "notifications",
        _uuid_pk(),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column("event_kind", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "channels",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
        ),
        sa.Column("deep_link", sa.Text(), nullable=True),
        sa.Column("dedup_key", sa.Text(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedup_key", name="uq_notifications_dedup_key"),
    )

    op.create_index(
        "ix_notifications_user_read_created",
        "notifications",
        ["user_id", "read_at", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_notifications_ws_kind_created",
        "notifications",
        ["workspace_id", "event_kind", sa.text("created_at DESC")],
    )

    # RLS — policy includes bypass disjunct so the worker (set_rls_bypass=True)
    # can INSERT rows, yet regular sessions see only their own rows.
    op.execute("ALTER TABLE notifications ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY notifications_recipient_access ON notifications
            USING (
                {bypass}
                OR user_id = current_setting('app.user_id', true)::uuid
            )
        """
    )

    # ------------------------------------------------------------------
    # notification_preferences
    # ------------------------------------------------------------------
    op.create_table(
        "notification_preferences",
        _uuid_pk(),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("event_kind", sa.Text(), nullable=False),
        sa.Column("in_app", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("email", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("sms", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("push", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("quiet_hours_start", sa.Time(), nullable=True),
        sa.Column("quiet_hours_end", sa.Time(), nullable=True),
        sa.Column("timezone", sa.Text(), nullable=False, server_default="'UTC'"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "event_kind", name="uq_notification_preferences_user_event"
        ),
    )

    # RLS — user-scoped + bypass
    op.execute("ALTER TABLE notification_preferences ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY notification_preferences_user_access ON notification_preferences
            USING (
                {bypass}
                OR user_id = current_setting('app.user_id', true)::uuid
            )
        """
    )

    # ------------------------------------------------------------------
    # users.sms_opt_in
    # ------------------------------------------------------------------
    op.add_column(
        "users",
        sa.Column(
            "sms_opt_in",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
    )


def downgrade() -> None:
    # Drop policies first, then tables, then the column
    op.execute(
        "DROP POLICY IF EXISTS notifications_recipient_access ON notifications"
    )
    op.execute(
        "DROP POLICY IF EXISTS notification_preferences_user_access ON notification_preferences"
    )

    op.drop_index("ix_notifications_user_read_created", table_name="notifications")
    op.drop_index("ix_notifications_ws_kind_created", table_name="notifications")
    op.drop_table("notifications")

    op.drop_table("notification_preferences")

    op.drop_column("users", "sms_opt_in")
