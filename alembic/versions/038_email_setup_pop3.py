"""POP3 (inbound) section for the per-user email setup: pop3_* columns.

Revision ID: 038_email_setup_pop3
Revises: 037_email_account_setup
Create Date: 2026-07-16

Design notes
------------
Adds a third protocol column group to ``inoutbound_email_setup`` —
``pop3_host`` / ``pop3_port`` / ``pop3_username`` /
``pop3_password_encrypted`` / ``pop3_security`` — mirroring the existing
``smtp_*`` / ``imap_*`` groups EXACTLY (037_email_account_setup). POP3 is a
second, independently optional INBOUND protocol alongside IMAP.

All five columns are ``nullable=True`` — SMTP, IMAP and POP3 are each
INDEPENDENTLY OPTIONAL; "at least one section configured" stays enforced by
``EmailSetupService.upsert`` at the application layer, exactly as 037 chose
for the first two sections (no DB-level CHECK across the groups).

CHECK constraint (D2, ``ck_`` naming convention)
    ``pop3_security`` IN ('ssl', 'starttls', 'none') — nullable column; a
    NULL value trivially satisfies a CHECK (Postgres only evaluates CHECK
    against non-NULL values), so nullable + this CHECK is correct as-is.
    Same shape as ``ck_inoutbound_email_setup_smtp_security`` /
    ``..._imap_security``.

RLS: unchanged — the table-level policy from 037 already covers new columns
(RLS is row-scoped, not column-scoped).

Downgrade
    Drop the CHECK, then the five columns. No data loss on upgrade
    (new nullable columns only).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "038_email_setup_pop3"
down_revision: str | None = "037_email_account_setup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "inoutbound_email_setup"


def upgrade() -> None:
    # POP3 is a second, independently optional inbound section — see the
    # "INDEPENDENTLY OPTIONAL" design note above. At least one section is
    # enforced at the application layer (EmailSetupService.upsert), not via
    # a DB CHECK — mirrors 037's choice for smtp_*/imap_*.
    op.add_column(_TABLE, sa.Column("pop3_host", sa.Text(), nullable=True))
    op.add_column(_TABLE, sa.Column("pop3_port", sa.Integer(), nullable=True))
    op.add_column(_TABLE, sa.Column("pop3_username", sa.Text(), nullable=True))
    op.add_column(_TABLE, sa.Column("pop3_password_encrypted", sa.Text(), nullable=True))
    op.add_column(_TABLE, sa.Column("pop3_security", sa.Text(), nullable=True))

    op.create_check_constraint(
        "ck_inoutbound_email_setup_pop3_security",
        _TABLE,
        "pop3_security IN ('ssl', 'starttls', 'none')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_inoutbound_email_setup_pop3_security", _TABLE, type_="check"
    )
    op.drop_column(_TABLE, "pop3_security")
    op.drop_column(_TABLE, "pop3_password_encrypted")
    op.drop_column(_TABLE, "pop3_username")
    op.drop_column(_TABLE, "pop3_port")
    op.drop_column(_TABLE, "pop3_host")
