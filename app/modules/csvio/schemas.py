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
    # True when this failed import kept its file and mapping, so the wizard can
    # offer a Retry rather than making the user upload and remap again.
    can_retry: bool = False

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


class SuggestedMapping(ColumnMapping):
    """A proposed mapping, with how sure the engine is about it.

    ``exact`` / ``high`` came from the header and can be applied silently;
    ``medium`` (a typo) and ``low`` (inferred from the cell values alone) want
    the user's eye before import. ``unmapped`` means the column is ignored.
    """

    confidence: str = "unmapped"


class ImportPreviewOut(BaseModel):
    """Response for POST /{record_type}/import/preview.

    ``upload_token`` is the workspace-prefixed storage key of the persisted
    upload; the client passes it back to /import/run so the worker streams the
    file from storage (no double upload).
    """

    columns: list[str]
    sample_rows: list[dict[str, str]]
    suggested_mappings: list[SuggestedMapping]
    upload_token: str
    # Total data rows in the file (what the import worker will see as `total`).
    total_rows: int = 0
    # Worksheet names, for XLSX uploads only — the wizard offers a sheet picker.
    sheets: list[str] = Field(default_factory=list)
    # The sheet these columns and rows came from. Absent for CSV.
    sheet: str | None = None


class DedupeConfig(BaseModel):
    """Dedupe behaviour for an import run.

    ``on_match`` default is ``skip`` (non-destructive): a row whose dedupe key
    matches an existing record is left untouched and reported as ``skipped``.
    ``update`` refreshes the existing record's mapped fields (``updated``).
    Deals never dedupe regardless of this setting.
    """

    on_match: Literal["skip", "update"] = "skip"


class ImportValidateIn(BaseModel):
    """Body for POST /{record_type}/import/validate.

    ``row_edits`` maps a row number (as returned in issues) to
    {csv_column: replacement value}; ``deleted_rows`` lists row numbers the
    user removed in the wizard.  Both are applied before validating so a
    re-validate reflects the user's fixes.

    ``defaults`` carries the Options-step per-import defaults (same shape as
    ImportRunIn.defaults, e.g. {"pipeline_id": ..., "stage_id": ...} for
    deals) so validation resolves pipeline/stage exactly like the import
    will under the chosen options.
    """

    upload_token: str
    mappings: list[ColumnMapping]
    no_header: bool = False
    # XLSX worksheet to validate; must match the one the import will read.
    sheet: str | None = None
    # Options-step per-import defaults, applied during validation.
    defaults: dict[str, str] = Field(default_factory=dict)
    row_edits: dict[int, dict[str, str]] = Field(default_factory=dict)
    deleted_rows: list[int] = Field(default_factory=list)


class RowIssueItem(BaseModel):
    """One problem found in one cell of a row."""

    column: str
    # Mapping target: builtin field name, "cf:<id>", or "tags".
    field: str
    message: str
    severity: Literal["error", "warning"]


class RowIssue(BaseModel):
    """All problems found in one row, with its mapped values for inline fixing."""

    row: int
    # {csv_column: value} for the MAPPED columns only.
    values: dict[str, str]
    errors: list[RowIssueItem]


class ImportValidateOut(BaseModel):
    """Response for POST /{record_type}/import/validate."""

    total_rows: int
    valid_rows: int
    issue_rows: int
    # Required builtin fields (e.g. full_name) not present in the mappings —
    # every row would fail; the wizard should send the user back to mapping.
    missing_required: list[str]
    issues: list[RowIssue]
    # True when more rows have problems than the issues list carries.
    truncated: bool = False
    # Rows the import's dedupe would match to an existing record (email CI
    # for leads, account-less full name for email-less rows, name CI for
    # accounts; always 0 for deals).  In-file repeats count from the second
    # occurrence.  These become skipped/updated per the dedupe setting — they
    # are NOT issues.
    duplicate_rows: int = 0


class ImportDiscardIn(BaseModel):
    """Body for POST /{record_type}/import/discard.

    Sent by the wizard when the user closes it after a preview without
    running the import, so the uploaded file is released immediately
    instead of waiting for the orphan purge.
    """

    upload_token: str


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
    # XLSX worksheet to import; None reads the first sheet with data.
    sheet: str | None = None
    # Cell fixes from the Validate step: {row_number: {csv_column: new value}}.
    row_edits: dict[int, dict[str, str]] = Field(default_factory=dict)
    # Rows removed in the Validate step (by the numbering used in issues).
    deleted_rows: list[int] = Field(default_factory=list)
