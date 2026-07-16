"""Per-user SMTP+IMAP email-account setup: inoutbound_email_setup table.

Revision ID: 037_email_account_setup
Revises: 036_csv_job_retry
Create Date: 2026-07-16

Design notes
------------
``inoutbound_email_setup`` is USER-scoped-global — a user's personal SMTP
(outbound) + IMAP (inbound) mailbox credentials span every
workspace/organization they belong to, exactly like ``calendar_connections``
(030_epic19_calendar.py) and, one level further back,
``web_push_subscriptions`` (025_epic26_web_push_subscriptions.py). NO
``organization_id`` / ``workspace_id`` columns. RLS policy is keyed on
``app.user_id`` with the standard ``app.rls_bypass`` disjunct — mirrors
``calendar_connections_user_access`` EXACTLY.

A partial UNIQUE index on ``(user_id) WHERE deleted_at IS NULL`` is the ON
CONFLICT target the service layer's upsert relies on — at most one *active*
setup row per user. Deleting a setup is a soft-delete (D4, no hard delete),
which frees the slot for a fresh save.

SMTP and IMAP are INDEPENDENTLY OPTIONAL (change request)
    All ten ``smtp_*`` / ``imap_*`` columns are ``nullable=True`` — a user
    may save only SMTP, only IMAP, or both. ``EmailSetupService.upsert``
    enforces "at least one section configured" at the application layer (a
    DB-level CHECK for "smtp_host IS NOT NULL OR imap_host IS NOT NULL"
    was deliberately skipped — the service already owns this rule and a
    second enforcement point would just be one more place to keep in sync).
    Only ``email_address`` and ``is_enabled`` stay NOT NULL.

CHECK constraints (D2, ``ck_`` naming convention)
    - ``smtp_security`` / ``imap_security`` IN ('ssl', 'starttls', 'none')
      — nullable columns; a NULL value trivially satisfies a CHECK (Postgres
      only evaluates CHECK against non-NULL values), so nullable + this
      CHECK is correct as-is.
    - ``last_test_status``                  IN ('success', 'failure')
      (nullable — never tested yet)

server_default trap (see 030_epic19_calendar.py's own note)
    ``last_test_status`` deliberately carries NO ``server_default`` (it is
    nullable and only ever set explicitly by the service layer after a real
    test run) — sidesteps the over-quoting trap entirely rather than risking
    it.

Downgrade
    Drop the policy, then NO FORCE, then the indexes, then the table —
    mirrors 030/025 exactly. No data loss on upgrade (new table only).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "037_email_account_setup"
down_revision: str | None = "036_csv_job_retry"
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
        "inoutbound_email_setup",
        _uuid_pk(),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("email_address", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        # SMTP and IMAP are each independently optional — see the "INDEPENDENTLY
        # OPTIONAL" design note above. At least one section is enforced at the
        # application layer (EmailSetupService.upsert), not via a DB CHECK.
        sa.Column("smtp_host", sa.Text(), nullable=True),
        sa.Column("smtp_port", sa.Integer(), nullable=True),
        sa.Column("smtp_username", sa.Text(), nullable=True),
        sa.Column("smtp_password_encrypted", sa.Text(), nullable=True),
        sa.Column("smtp_security", sa.Text(), nullable=True),
        sa.Column("imap_host", sa.Text(), nullable=True),
        sa.Column("imap_port", sa.Integer(), nullable=True),
        sa.Column("imap_username", sa.Text(), nullable=True),
        sa.Column("imap_password_encrypted", sa.Text(), nullable=True),
        sa.Column("imap_security", sa.Text(), nullable=True),
        sa.Column(
            "is_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True),
        # No server_default — see "server_default trap" note above. The
        # repository/service layer always supplies status explicitly.
        sa.Column("last_test_status", sa.Text(), nullable=True),
        sa.Column("last_test_error", sa.Text(), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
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
        # Soft-delete only (D4) — no purged_at; this is a user-global
        # settings row, not a trash-listed record.
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "smtp_security IN ('ssl', 'starttls', 'none')",
            name="ck_inoutbound_email_setup_smtp_security",
        ),
        sa.CheckConstraint(
            "imap_security IN ('ssl', 'starttls', 'none')",
            name="ck_inoutbound_email_setup_imap_security",
        ),
        sa.CheckConstraint(
            "last_test_status IN ('success', 'failure')",
            name="ck_inoutbound_email_setup_last_test_status",
        ),
    )

    op.create_index(
        "ix_inoutbound_email_setup_user_id",
        "inoutbound_email_setup",
        ["user_id"],
    )

    # Partial UNIQUE: at most one *active* setup row per user. This is the
    # ON CONFLICT target for the service layer's upsert.
    op.create_index(
        "uq_inoutbound_email_setup_user_active",
        "inoutbound_email_setup",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    # RLS — mirrors calendar_connections_user_access
    # (030_epic19_calendar.py) EXACTLY. Per-user scoping.
    op.execute("ALTER TABLE inoutbound_email_setup ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE inoutbound_email_setup FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY inoutbound_email_setup_user_access ON inoutbound_email_setup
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
        "DROP POLICY IF EXISTS inoutbound_email_setup_user_access "
        "ON inoutbound_email_setup"
    )
    op.execute("ALTER TABLE inoutbound_email_setup NO FORCE ROW LEVEL SECURITY")
    op.drop_index(
        "uq_inoutbound_email_setup_user_active",
        table_name="inoutbound_email_setup",
    )
    op.drop_index(
        "ix_inoutbound_email_setup_user_id",
        table_name="inoutbound_email_setup",
    )
    op.drop_table("inoutbound_email_setup")
