"""ORM model for the csvio module — EPIC-18."""

from __future__ import annotations

import uuid

from sqlalchemy import Index, Integer, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import Timestamped, UUIDPrimaryKey


class CsvJob(Base, UUIDPrimaryKey, Timestamped):
    """Tracks the lifecycle of a CSV import or export job.

    Columns
    -------
    id              uuid7 PK (via UUIDPrimaryKey mixin)
    organization_id the org that owns this job
    workspace_id    the workspace that owns this job (RLS scope)
    created_by      the user who requested the job
    kind            'import' | 'export'
    record_type     'lead' | 'account' | 'deal'
    name            display name for the job — the uploaded file's name,
                    user-editable in the import wizard (nullable)
    status          'pending' | 'running' | 'completed' | 'failed'
    total           total rows in the source file / export query
    processed       rows processed so far
    created         rows created (import only)
    updated         rows updated (import only)
    skipped         rows skipped (import only)
    error           rows that errored (import only)
    result_storage_key  storage key for the completed output file (nullable)
    error_message   top-level error message when status='failed' (nullable)
    created_at / updated_at   via Timestamped mixin
    """

    __tablename__ = "csv_jobs"
    __table_args__ = (
        Index("ix_csv_jobs_workspace_status", "workspace_id", "status"),
        Index("ix_csv_jobs_workspace_kind", "workspace_id", "kind"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    record_type: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending", server_default="'pending'"
    )

    # Progress / result counts
    total: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    processed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    updated: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    skipped: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    error: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    result_storage_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Everything needed to run an import again. The task's arguments otherwise
    # live only in the Celery message, which dies with the task, so a failed
    # import could not be retried without re-uploading and remapping.
    # Null for exports, and for imports created before migration 036.
    upload_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    import_config: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
