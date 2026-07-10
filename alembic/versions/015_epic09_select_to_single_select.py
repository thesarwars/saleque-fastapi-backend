"""EPIC-09: canonicalize custom_fields.field_type 'select' -> 'single_select'.

The custom-field type was renamed from 'select' to 'single_select' to match the
spec (single/multi-select). `field_type` is a free String(32) with no DB enum, so
this is a pure data backfill of any rows created under the old name.

Revision ID: 015_epic09_select_to_single_select
Revises: 014_epic10_attachments
Create Date: 2026-06-18
"""

from collections.abc import Sequence

from alembic import op

revision: str = "015_epic09_select_to_single_select"
down_revision: str | None = "014_epic10_attachments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE custom_fields SET field_type = 'single_select' "
        "WHERE field_type = 'select'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE custom_fields SET field_type = 'select' "
        "WHERE field_type = 'single_select'"
    )
