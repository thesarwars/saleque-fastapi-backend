"""Drop dead fts_vector column from deals table.

The fts_vector TSVECTOR column was never populated and creates a model/DB
divergence. The GIN FTS index (ix_deals_fts) is an expression index on
to_tsvector('english', name || ' ' || coalesce(contact_name, '')) and does NOT
depend on this column — it stays in place.

Revision ID: 012_drop_deals_fts_vector_column
Revises: 011_epic06_deals
Create Date: 2026-06-14
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "012_drop_deals_fts_vector_column"
down_revision: str | None = "011_epic06_deals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("deals", "fts_vector")


def downgrade() -> None:
    op.add_column(
        "deals",
        sa.Column("fts_vector", postgresql.TSVECTOR(), nullable=True),
    )
