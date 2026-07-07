"""EPIC-18 follow-up: csv_jobs.name display name.

Revision ID: 031_csvio_job_name
Revises: 030_epic19_calendar
Create Date: 2026-07-03

Adds a nullable ``name`` text column to ``csv_jobs`` — the display name for
the job.  For imports it is the uploaded file's name, editable by the user on
the wizard's Options step; older rows (and jobs enqueued without a name) stay
NULL and the UI falls back to the record type + kind.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "031_csvio_job_name"
down_revision: str | None = "030_epic19_calendar"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("csv_jobs", sa.Column("name", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("csv_jobs", "name")
