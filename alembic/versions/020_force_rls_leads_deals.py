"""Add FORCE ROW LEVEL SECURITY to leads and deals tables.

Revision ID: 020_force_rls_leads_deals
Revises: 019_epic14_leads_analytics_index

Both tables were created with ENABLE ROW LEVEL SECURITY but without
FORCE ROW LEVEL SECURITY.  Without FORCE, PostgreSQL does not apply
the workspace-isolation RLS policy to the table owner (the ``saleque``
DB user used by the API and workers), effectively bypassing tenant
isolation for that user.

The initial schema migration (001) correctly applies both ENABLE and
FORCE for all tables it creates.  This migration closes the gap for
the ``leads`` and ``deals`` tables which were added later and missed
the FORCE clause.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "020_force_rls_leads_deals"
down_revision: str | None = "019_epic14_leads_analytics_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE leads FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE deals FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("ALTER TABLE leads NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE deals NO FORCE ROW LEVEL SECURITY")
