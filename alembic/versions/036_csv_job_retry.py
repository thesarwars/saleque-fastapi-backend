"""Persist an import job's source file and settings so a failed run can be retried.

Revision ID: 036_csv_job_retry
Revises: 035_epic15_credits
Create Date: 2026-07-10

A failed import could not be retried: the upload token and the column mapping
only ever lived in the Celery message, which dies with the task. The job row
kept counters and nothing else, so the wizard could offer no way back — the user
had to re-upload the file and remap every column.

``upload_token`` is the storage key of the source file. It is already made
permanent when the import runs (``AttachmentService.finalize_import_upload``),
so the bytes outlive a failure.

``import_config`` is the rest of the run: mappings, dedupe choice, per-import
defaults, the no-header flag, the chosen worksheet, and the Validate-step cell
edits and deleted rows. JSONB rather than columns because it is opaque to the
database — it is replayed into the task, never queried.

Both are nullable: export jobs have neither, and import jobs created before this
migration have no settings to recover. The retry endpoint treats a missing value
as "not retryable" rather than guessing.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "036_csv_job_retry"
down_revision: str | None = "035_epic15_credits"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("csv_jobs", sa.Column("upload_token", sa.Text(), nullable=True))
    op.add_column(
        "csv_jobs",
        sa.Column("import_config", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("csv_jobs", "import_config")
    op.drop_column("csv_jobs", "upload_token")
