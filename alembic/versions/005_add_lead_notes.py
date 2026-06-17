"""Add notes column to leads table.

Revision ID: 005_add_lead_notes
Revises: 004_epic04_leads
Create Date: 2026-06-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "005_add_lead_notes"
down_revision: str | None = "004_epic04_leads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("leads", sa.Column("notes", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("leads", "notes")
