"""EPIC-28 (STORY-080): widen attachment_links.parent_kind to add 'mail_message'.

Revision ID: 040_attachment_mail_message
Revises: 039_mailbox
Create Date: 2026-07-17

Design notes
------------
Mail attachments (compose uploads + persisted inbound files, STORY-080) reuse
the existing attachments module — no parallel upload path — so
``attachment_links.parent_kind`` must accept ``mail_message`` alongside the
five record kinds it already allows (``ck_attachment_links_parent_kind``,
migration 014_epic10_attachments). This migration ONLY widens that CHECK; it
does not touch ``attachment_links`` rows, indexes, or RLS.

Upgrade
    Drop + recreate ``ck_attachment_links_parent_kind`` (same name) with the
    original five values PLUS ``mail_message``, in the same order.

Downgrade
    Drop + recreate the CHECK with the original five-value list. This is a
    STRICT narrowing: if any ``attachment_links`` row already has
    ``parent_kind = 'mail_message'`` at downgrade time, Postgres validates
    the new CHECK against existing rows and the ``ADD CONSTRAINT`` fails
    loudly (a constraint-violation error) — the downgrade never deletes or
    rewrites rows to force success (no-hard-delete rule). Operators must
    remove/re-park those rows via the application (not this migration)
    before downgrading past this revision.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "040_attachment_mail_message"
down_revision: str | None = "039_mailbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "attachment_links"
_CONSTRAINT = "ck_attachment_links_parent_kind"
_KINDS_BEFORE = "'lead', 'account', 'deal', 'task', 'activity'"
_KINDS_AFTER = "'lead', 'account', 'deal', 'task', 'activity', 'mail_message'"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        f"parent_kind IN ({_KINDS_AFTER})",
    )


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    # Narrowing back to the original five values — see the module docstring:
    # this fails loudly (does not delete rows) if any 'mail_message' link
    # rows exist.
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        f"parent_kind IN ({_KINDS_BEFORE})",
    )
