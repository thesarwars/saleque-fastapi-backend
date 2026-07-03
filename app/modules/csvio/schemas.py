"""Pydantic schemas for the csvio module — EPIC-18."""

from __future__ import annotations

import datetime
import uuid
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# Literal enums (used by service + API layers)
# ---------------------------------------------------------------------------


class CsvJobKind(StrEnum):
    """Whether the job is a CSV import or export."""

    import_ = "import"
    export = "export"


class CsvJobRecordType(StrEnum):
    """The CRM record type targeted by the job."""

    lead = "lead"
    account = "account"
    deal = "deal"


class CsvJobStatus(StrEnum):
    """Lifecycle status of a csv_jobs row."""

    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"


# ---------------------------------------------------------------------------
# Output schemas
# ---------------------------------------------------------------------------


class CsvJobOut(BaseModel):
    """Public representation of a csv_jobs row.

    ``download_url`` is computed by the API layer (presigned URL or local
    fallback endpoint).  It is NOT stored in the database — T4 fills it in
    once the result_storage_key is set.  For T1 it is always None.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    record_type: str
    # Display name (uploaded file name, user-editable); NULL for older jobs.
    name: str | None = None
    status: str

    # Progress counts
    total: int
    processed: int
    created: int
    updated: int
    skipped: int
    error: int

    # Computed / nullable
    download_url: str | None = None
    error_message: str | None

    created_at: datetime.datetime
    updated_at: datetime.datetime


# ---------------------------------------------------------------------------
# Export / job enqueue
# ---------------------------------------------------------------------------


class ExportRunIn(BaseModel):
    """Optional body for POST /{record_type}/export.

    All fields are optional — the worker uses sensible defaults when omitted.
    ``ids`` restricts the export to a specific set of record ids (all records
    exported when None).  ``include_custom_fields`` and ``include_tags``
    control whether extra columns are appended to the builtin columns.
    """

    ids: list[uuid.UUID] | None = None
    include_custom_fields: bool = True
    include_tags: bool = True


class JobEnqueueOut(BaseModel):
    """202 response when an export/import job is enqueued."""

    job_id: uuid.UUID
    status: str = "pending"


# ---------------------------------------------------------------------------
# Import preview + run
# ---------------------------------------------------------------------------


class ColumnMapping(BaseModel):
    """Maps one CSV column to an import target.

    ``target`` is a builtin field name, ``cf:<custom_field_id>``, ``tags``, or
    empty string (column ignored).
    """

    column: str
    target: str = ""


class ImportPreviewOut(BaseModel):
    """Response for POST /{record_type}/import/preview.

    ``upload_token`` is the workspace-prefixed storage key of the persisted
    upload; the client passes it back to /import/run so the worker streams the
    file from storage (no double upload).
    """

    columns: list[str]
    sample_rows: list[dict[str, str]]
    suggested_mappings: list[ColumnMapping]
    upload_token: str
    # Total data rows in the file (what the import worker will see as `total`).
    total_rows: int = 0


class DedupeConfig(BaseModel):
    """Dedupe behaviour for an import run.

    ``on_match`` default is ``skip`` (non-destructive): a row whose dedupe key
    matches an existing record is left untouched and reported as ``skipped``.
    ``update`` refreshes the existing record's mapped fields (``updated``).
    Deals never dedupe regardless of this setting.
    """

    on_match: Literal["skip", "update"] = "skip"


class ImportRunIn(BaseModel):
    """Body for POST /{record_type}/import/run."""

    upload_token: str
    mappings: list[ColumnMapping]
    # Display name for the job — prefilled with the uploaded file's name,
    # editable by the user on the wizard's Options step.
    name: str | None = Field(default=None, max_length=255)
    dedupe: DedupeConfig = Field(default_factory=DedupeConfig)
    # Per-import defaults, e.g. {"pipeline_id": "...", "stage_id": "..."} for deals.
    defaults: dict[str, str] = Field(default_factory=dict)
    # When True the first row is data, not a header; columns are labelled A, B, C …
    no_header: bool = False
