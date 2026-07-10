"""Add sells_description to workspaces table (EPIC-16 STORY-059).

Revision ID: 021_epic16_workspace_sells_description
Revises: 020_force_rls_leads_deals

Captures the onboarding 'what do you sell' answer at the workspace level.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "021_epic16_workspace_sells_description"
down_revision: str | None = "020_force_rls_leads_deals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "workspaces",
        sa.Column("sells_description", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("workspaces", "sells_description")
