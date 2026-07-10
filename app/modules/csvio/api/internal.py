"""Internal API for the csvio module — EPIC-18.

Endpoints
---------
GET  /api/internal/jobs
    Lists the workspace's csv_jobs newest-first; optional kind /
    record_type (plural) filters + limit (default 20, max 100).

GET  /api/internal/jobs/{job_id}
    Returns the CsvJobOut for the authenticated caller's workspace.
    download_url is populated when status == 'completed' and
    result_storage_key is set (T3 update).

GET  /api/internal/jobs/{job_id}/download
    Streams the result CSV bytes (local fallback; S3 uses download_url
    presigned URL directly).

POST /api/internal/{record_type}/export   (STORY-067)
    Enqueue a background export job; returns 202 JobEnqueueOut.

POST /api/internal/{record_type}/import/preview   (STORY-068)
    Parse uploaded CSV bytes, return columns + sample + suggested mappings
    + upload_token for subsequent /import/run call.

POST /api/internal/{record_type}/import/validate
    Dry-run validation of the mapped columns against the stored upload;
    returns per-row issues so the wizard's Validate step can offer inline
    fixes / row deletion before running the import.

POST /api/internal/{record_type}/import/run   (STORY-068)
    Enqueue a background import job; returns 202 JobEnqueueOut.

POST /api/internal/{record_type}/import/discard
    Release an abandoned previewed upload (deletes bytes + soft-deletes the
    temporary file-library entry); 204, idempotent.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Response, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import has_permission
from app.core.security import AccessClaims
from app.modules.attachment.service import AttachmentService
from app.modules.attachment.storage import get_storage
from app.modules.auth.models import User
from app.modules.csvio import mapping as csv_mapping
from app.modules.csvio import parsing as csv_parsing
from app.modules.csvio import validation as csv_validation
from app.modules.csvio.schemas import (
    SuggestedMapping,
    CsvJobOut,
    ExportRunIn,
    ImportDiscardIn,
    ImportPreviewOut,
    ImportRunIn,
    ImportValidateIn,
    ImportValidateOut,
    JobEnqueueOut,
)
from app.modules.csvio.service import CsvJobService
from app.modules.account.service import AccountService
from app.modules.custom_field.service import CustomFieldService
from app.modules.lead.service import LeadService
from app.modules.pipeline.service import PipelineService
from app.workers.tasks.csvio import export_csv
from app.workers.tasks.csvio import import_run as import_run_task

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_VALID_RECORD_TYPES = {"leads", "accounts", "deals"}
_PLURAL_TO_SINGULAR = {"leads": "lead", "accounts": "account", "deals": "deal"}

_EXPORT_UPLOAD_SIZE_LIMIT = 10 * 1024 * 1024  # 10 MB
# The upload UI promises "Max 10 MB · 10,000 rows"; a wide-but-short file can
# sit under the byte cap and still carry far more rows than that.
_MAX_IMPORT_ROWS = 10_000


def _singular(record_type: str) -> str:
    return _PLURAL_TO_SINGULAR[record_type]


def _guard_record_type(record_type: str) -> None:
    if record_type not in _VALID_RECORD_TYPES:
        raise AppError(
            "E_VALIDATION",
            f"record_type must be one of: {', '.join(sorted(_VALID_RECORD_TYPES))}",
            status_code=422,
        )


def _guard_upload_token(token: str, ws_id: uuid.UUID) -> None:
    """upload_token must be workspace-scoped and be an import upload artifact."""
    if not token.startswith(f"{ws_id}/"):
        raise AppError(
            "E_FORBIDDEN",
            "The upload_token does not belong to your workspace.",
            status_code=403,
        )
    filename_part = token.rsplit("/", 1)[-1]
    if "csv-import-upload" not in filename_part:
        raise AppError(
            "E_FORBIDDEN",
            "The upload_token is not a valid import upload artifact.",
            status_code=403,
        )


def _require_perm(claims: AccessClaims, perm: str) -> None:
    """Enforce *perm* on the caller (record_type is a path param, so the
    scope is resolved per-request rather than via a static require() dep —
    mirrors the read:{type}:workspace / create:{type} scopes used by the
    sibling lead/account/deal endpoints).
    """
    if not has_permission(claims.roles, perm):
        raise AppError(
            "E_PERM_DENIED",
            "You don't have permission to perform this action",
            status_code=403,
        )


# ---------------------------------------------------------------------------
# Router for /jobs/* endpoints
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/jobs", tags=["csv-jobs"])


def _job_out(job) -> CsvJobOut:  # noqa: ANN001 — CsvJob ORM row
    """Build the public CsvJobOut for a job row.

    download_url is populated when status == 'completed' and
    result_storage_key is set:
    - S3 backend  → presigned URL (short TTL).
    - Local backend → authenticated fallback endpoint.
    """
    download_url: str | None = None
    if job.status == "completed" and job.result_storage_key:
        storage = get_storage()
        public = storage.public_url(job.result_storage_key)
        download_url = public if public is not None else f"/api/internal/jobs/{job.id}/download"

    # Imports from before migration 036 kept no settings, so they cannot be
    # replayed. The source file is checked when the retry is actually requested;
    # a stat call per row of the job list would be too expensive here.
    can_retry = (
        job.kind == "import"
        and job.status == "failed"
        and bool(job.upload_token)
        and bool(job.import_config)
    )

    return CsvJobOut(
        id=job.id,
        kind=job.kind,
        record_type=job.record_type,
        name=job.name,
        status=job.status,
        total=job.total,
        processed=job.processed,
        created=job.created,
        updated=job.updated,
        skipped=job.skipped,
        error=job.error,
        download_url=download_url,
        error_message=job.error_message,
        can_retry=can_retry,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


@router.get(
    "",
    response_model=list[CsvJobOut],
)
async def list_csv_jobs(
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    kind: str | None = None,
    record_type: str | None = None,
    limit: int = 20,
) -> list[CsvJobOut]:
    """List the caller's workspace csv_jobs, newest first.

    Optional filters: ``kind`` ('import' | 'export') and ``record_type``
    (plural, matching the record endpoints: 'leads' | 'accounts' | 'deals').
    ``limit`` is clamped to 1..100 (default 20).
    """
    if kind is not None and kind not in ("import", "export"):
        raise AppError(
            "E_VALIDATION", "kind must be 'import' or 'export'", status_code=422
        )
    singular: str | None = None
    if record_type is not None:
        _guard_record_type(record_type)
        singular = _singular(record_type)

    workspace_id = uuid.UUID(claims.workspace_id)
    svc = CsvJobService(session)
    jobs = await svc.list_jobs(
        workspace_id,
        kind=kind,
        record_type=singular,
        limit=max(1, min(limit, 100)),
    )
    return [_job_out(job) for job in jobs]


@router.get(
    "/{job_id}",
    response_model=CsvJobOut,
)
async def get_csv_job(
    job_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CsvJobOut:
    """Return the csv_jobs row for the authenticated caller's workspace.

    RLS scopes the session to the caller's workspace (via app.workspace_id
    set in get_current_user → apply_session_rls).  The service also
    applies an explicit workspace_id filter.

    Returns 404 when:
    - The job_id does not exist at all.
    - The job belongs to a different workspace (RLS hides it).
    """
    workspace_id = uuid.UUID(claims.workspace_id)
    svc = CsvJobService(session)
    job = await svc.get_job(job_id, workspace_id)
    return _job_out(job)


@router.get(
    "/{job_id}/download",
)
async def download_csv_job(
    job_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    """Stream a completed CSV export or import-result file to the caller.

    LOCAL BACKEND FALLBACK ONLY.
    For S3, download_url is already a presigned URL and this endpoint is not
    called by the frontend.

    Security (two-guard model):
    Guard 1 — workspace ownership:
        result_storage_key MUST start with ``{workspace_id}/``.
    Guard 2 — artifact-type:
        The filename portion MUST contain ``csv-export`` OR ``csv-import-result``
        to prevent serving unrelated artifacts through this endpoint.
    """
    workspace_id = uuid.UUID(claims.workspace_id)
    svc = CsvJobService(session)
    job = await svc.get_job(job_id, workspace_id)

    if job.status != "completed" or job.result_storage_key is None:
        raise AppError(
            "E_NOT_READY",
            "Job is not complete yet; retry after status == 'completed'.",
            status_code=409,
        )

    storage_key = job.result_storage_key

    # Guard 1 — workspace ownership.
    if not storage_key.startswith(f"{workspace_id}/"):
        raise AppError(
            "E_FORBIDDEN",
            "The requested artifact does not belong to your workspace.",
            status_code=403,
        )

    # Guard 2 — artifact-type.
    filename_part = storage_key.rsplit("/", 1)[-1]
    if "csv-export" not in filename_part and "csv-import-result" not in filename_part:
        raise AppError(
            "E_FORBIDDEN",
            "The requested key is not a CSV export or import-result artifact.",
            status_code=403,
        )

    storage = get_storage()
    try:
        data = storage.open(storage_key)
    except FileNotFoundError as exc:
        raise AppError(
            "E_NOT_FOUND",
            "Export artifact not found. It may have expired or been deleted.",
            status_code=404,
        ) from exc

    return Response(
        content=data,
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename_part}"',
            "Content-Length": str(len(data)),
        },
    )


# ---------------------------------------------------------------------------
# Router for /{record_type}/* endpoints
# ---------------------------------------------------------------------------

record_router = APIRouter(tags=["csv-io"])


@record_router.post(
    "/{record_type}/export",
    status_code=202,
    response_model=JobEnqueueOut,
)
async def export_records(
    record_type: str,
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    body: ExportRunIn | None = None,
) -> JobEnqueueOut:
    """Enqueue a background CSV export for leads, accounts, or deals.

    Optional body:
      ids: list of record UUIDs to export (null = all).
      include_custom_fields: whether to append custom-field columns (default True).
      include_tags: whether to append a tags column (default True).

    Returns 202 with the job_id so the frontend can poll GET /jobs/{id}.
    """
    _guard_record_type(record_type)
    singular = _singular(record_type)
    _require_perm(claims, f"read:{singular}:workspace")

    if body is None:
        body = ExportRunIn()

    org_id = uuid.UUID(claims.org_id)
    ws_id = uuid.UUID(claims.workspace_id)
    user_id = uuid.UUID(claims.sub)

    svc = CsvJobService(session)
    job = await svc.create_job(
        kind="export",
        record_type=singular,
        organization_id=org_id,
        workspace_id=ws_id,
        created_by=user_id,
    )
    await session.commit()

    # Enqueue AFTER commit so the job row is durable.
    ids_str = [str(i) for i in body.ids] if body.ids is not None else None
    export_csv.delay(
        job_id=str(job.id),
        organization_id=str(org_id),
        workspace_id=str(ws_id),
        user_id=str(user_id),
        record_type=singular,
        ids=ids_str,
        include_custom_fields=body.include_custom_fields,
        include_tags=body.include_tags,
    )

    return JobEnqueueOut(job_id=job.id, status="pending")


@record_router.post(
    "/{record_type}/import/preview",
    response_model=ImportPreviewOut,
)
async def import_preview(
    record_type: str,
    file: UploadFile,
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    no_header: Annotated[bool, Form()] = False,
    sheet: Annotated[str | None, Form()] = None,
) -> ImportPreviewOut:
    """Parse an uploaded CSV and return columns, sample rows, suggested mappings.

    The uploaded bytes are persisted to storage so /import/run can stream from
    there (no double upload).  The returned ``upload_token`` is the storage key.
    """
    _guard_record_type(record_type)
    singular = _singular(record_type)
    _require_perm(claims, f"create:{singular}")

    ws_id = uuid.UUID(claims.workspace_id)

    content = await file.read()
    if not content:
        raise AppError("E_VALIDATION", "Uploaded file is empty.", status_code=400)
    if len(content) > _EXPORT_UPLOAD_SIZE_LIMIT:
        raise AppError(
            "E_VALIDATION",
            f"File exceeds the 10 MB limit ({len(content)} bytes).",
            status_code=400,
        )

    # Accept .csv, .tsv and .xlsx; reject anything else. A .tsv needs no special
    # handling — the parser sniffs the delimiter.
    # Use filename extension as primary signal; magic bytes as fallback.
    fname = (file.filename or "").lower()
    is_xlsx = fname.endswith(".xlsx") or csv_parsing.is_xlsx_content(content)
    is_csv = fname.endswith((".csv", ".tsv"))
    if not is_xlsx and not is_csv:
        raise AppError(
            "E_VALIDATION",
            "Only .csv, .tsv and .xlsx files are supported.",
            status_code=400,
        )

    try:
        # Only XLSX has sheets; a CSV ignores the parameter entirely.
        sheets = csv_parsing.list_sheets(content) if is_xlsx else []
        active_sheet = (sheet or csv_parsing.first_data_sheet(content)) if is_xlsx else None

        columns, sample = csv_parsing.read_header_and_sample(
            content, sample_rows=50, xlsx=is_xlsx, no_header=no_header, sheet=active_sheet
        )
        total_rows = sum(
            1
            for _ in csv_parsing.iter_rows(
                content, xlsx=is_xlsx, no_header=no_header, sheet=active_sheet
            )
        )
    except ValueError as exc:
        raise AppError("E_VALIDATION", str(exc), status_code=400) from exc

    if total_rows > _MAX_IMPORT_ROWS:
        raise AppError(
            "E_VALIDATION",
            f"File has {total_rows:,} rows; the limit is {_MAX_IMPORT_ROWS:,}. "
            "Split it into smaller files and import them one at a time.",
            status_code=400,
        )

    # Build custom-field label map for suggestions.
    cf_svc = CustomFieldService(session)
    cf_list = await cf_svc.list_fields(
        workspace_id=ws_id, applies_to=singular, limit=100
    )
    cf_labels: dict[str, str] = {
        str(f.id): (f.name or "") for f in cf_list.items
    }

    raw_suggestions = csv_mapping.suggest_mappings(
        singular, columns, cf_labels, sample_rows=sample, no_header=no_header
    )
    suggested_mappings = [SuggestedMapping(**m) for m in raw_suggestions]

    # Persist uploaded bytes so /import/run can stream from storage.  The
    # upload is registered as a (temporary) workspace file via the attachment
    # service so it appears in the file library and counts against the
    # storage quota; /import/run flips it permanent, and abandoned previews
    # are reclaimed by the attachment orphan purge.
    ext = "xlsx" if (is_xlsx or fname.endswith(".xlsx")) else "csv"
    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if ext == "xlsx" else "text/csv"
    att_svc = AttachmentService(session)
    att = await att_svc.store_import_upload(
        content=content,
        filename=file.filename or f"import.{ext}",
        key_hint=f"csv-import-upload-{singular}.{ext}",
        mime_type=media_type,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=ws_id,
        uploaded_by=uuid.UUID(claims.sub),
    )
    upload_token = att.storage_key
    await session.commit()

    return ImportPreviewOut(
        columns=columns,
        sample_rows=sample,
        suggested_mappings=suggested_mappings,
        upload_token=upload_token,
        total_rows=total_rows,
        sheets=sheets,
        sheet=active_sheet,
    )


@record_router.post(
    "/{record_type}/import/run",
    status_code=202,
    response_model=JobEnqueueOut,
)
async def import_run(
    record_type: str,
    body: ImportRunIn,
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> JobEnqueueOut:
    """Enqueue a background import job for the previously uploaded CSV.

    ``body.upload_token`` must be the token returned by /import/preview.
    The token is validated to belong to this workspace and to be an import
    upload artifact before the job is created.

    Returns 202 with the job_id so the frontend can poll GET /jobs/{id}.
    """
    _guard_record_type(record_type)
    singular = _singular(record_type)
    _require_perm(claims, f"create:{singular}")

    org_id = uuid.UUID(claims.org_id)
    ws_id = uuid.UUID(claims.workspace_id)
    user_id = uuid.UUID(claims.sub)

    token = body.upload_token
    _guard_upload_token(token, ws_id)

    # Everything the task needs, kept on the job so a failed run can be retried
    # without re-uploading and remapping. Row numbers are dict keys, so they go
    # over JSON as strings — exactly as they reach the Celery task.
    import_config = {
        "mappings": [m.model_dump() for m in body.mappings],
        "dedupe_on_match": body.dedupe.on_match,
        "defaults": body.defaults,
        "no_header": body.no_header,
        "sheet": body.sheet,
        "row_edits": {str(k): v for k, v in body.row_edits.items()},
        "deleted_rows": body.deleted_rows,
    }

    svc = CsvJobService(session)
    job = await svc.create_job(
        kind="import",
        record_type=singular,
        organization_id=org_id,
        workspace_id=ws_id,
        created_by=user_id,
        name=(body.name or "").strip() or None,
        upload_token=token,
        import_config=import_config,
    )
    # The uploaded CSV is now in use: make its file-library entry permanent
    # (it was registered temporary at /import/preview) and give it the
    # user's display name.
    att_svc = AttachmentService(session)
    await att_svc.finalize_import_upload(
        workspace_id=ws_id,
        storage_key=token,
        name=(body.name or "").strip() or None,
    )
    await session.commit()

    # Enqueue AFTER commit so the job row is durable.
    import_run_task.delay(
        job_id=str(job.id),
        organization_id=str(org_id),
        workspace_id=str(ws_id),
        user_id=str(user_id),
        record_type=singular,
        upload_token=token,
        **import_config,
    )

    return JobEnqueueOut(job_id=job.id, status="pending")


@record_router.post(
    "/{record_type}/import/jobs/{job_id}/retry",
    status_code=202,
    response_model=JobEnqueueOut,
)
async def import_retry(
    record_type: str,
    job_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> JobEnqueueOut:
    """Run a failed import again, reusing its stored file and column mapping.

    The worker resumes after the rows an earlier attempt committed, so a retry
    of a partially-imported job does not duplicate them.
    """
    _guard_record_type(record_type)
    singular = _singular(record_type)
    _require_perm(claims, f"create:{singular}")

    ws_id = uuid.UUID(claims.workspace_id)
    svc = CsvJobService(session)

    # Validate before touching the row: a mapping is worthless without the file
    # it was mapped against, and a rejected retry must leave the job failed.
    job = await svc.load_retryable_import(job_id, ws_id)
    if not get_storage().exists(job.upload_token):
        raise AppError(
            "E_VALIDATION",
            "The uploaded file is no longer available — please upload it again",
            status_code=422,
        )

    job = await svc.requeue_import(job_id, ws_id)
    await session.commit()

    import_run_task.delay(
        job_id=str(job.id),
        organization_id=str(job.organization_id),
        workspace_id=str(job.workspace_id),
        user_id=str(job.created_by),
        record_type=job.record_type,
        upload_token=job.upload_token,
        **job.import_config,
    )

    return JobEnqueueOut(job_id=job.id, status="pending")


@record_router.post(
    "/{record_type}/import/validate",
    response_model=ImportValidateOut,
)
async def import_validate(
    record_type: str,
    body: ImportValidateIn,
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ImportValidateOut:
    """Dry-run validation of the uploaded file's MAPPED columns.

    Applies the user's ``row_edits`` / ``deleted_rows`` first, then checks
    every remaining row against the same coercion rules the import applies
    (required name field, email shape, numeric/date parses, enum values,
    custom-field types).  The Options-step settings participate via
    ``body.defaults``: for deals, pipeline/stage is resolved with the same
    layering as the import (mapped column → wizard default → workspace
    default), so changing the Options and re-validating changes the result.
    Nothing is written — the wizard shows the issues so the user can fix
    cells or drop rows before running the import.
    """
    _guard_record_type(record_type)
    singular = _singular(record_type)
    _require_perm(claims, f"create:{singular}")

    ws_id = uuid.UUID(claims.workspace_id)
    _guard_upload_token(body.upload_token, ws_id)

    storage = get_storage()
    try:
        content = storage.open(body.upload_token)
    except FileNotFoundError as exc:
        raise AppError(
            "E_NOT_FOUND",
            "The uploaded file is no longer available — please upload it again.",
            status_code=404,
        ) from exc

    is_xlsx = body.upload_token.lower().endswith(".xlsx")
    deleted = set(body.deleted_rows)
    rows: list[tuple[int, dict[str, str]]] = []
    try:
        for line_no, row in csv_parsing.iter_rows(
            content, xlsx=is_xlsx, no_header=body.no_header, sheet=body.sheet
        ):
            if line_no in deleted:
                continue
            edits = body.row_edits.get(line_no)
            if edits:
                row = {**row, **edits}
            rows.append((line_no, row))
    except ValueError as exc:
        raise AppError("E_VALIDATION", str(exc), status_code=400) from exc

    cf_svc = CustomFieldService(session)
    cf_list = await cf_svc.list_fields(
        workspace_id=ws_id, applies_to=singular, limit=100
    )
    cf_types = {str(f.id): f.field_type for f in cf_list.items}

    # Deals: snapshot the workspace pipelines so validation can resolve
    # pipeline/stage with the Options-step defaults exactly like the import.
    pipelines: list[csv_validation.PipelineInfo] | None = None
    if singular == "deal":
        pls = await PipelineService(session).list(workspace_id=ws_id)
        pipelines = [
            csv_validation.PipelineInfo(
                id=str(p.id),
                name=p.name,
                is_default=bool(p.is_default),
                stages=[
                    csv_validation.StageInfo(
                        id=str(s.id),
                        name=s.name,
                        is_default=bool(s.is_default),
                        position=s.position,
                    )
                    for s in p.stages
                    if s.deleted_at is None
                ],
            )
            for p in pls
        ]

    mappings_dicts = [m.model_dump() for m in body.mappings]
    result = csv_validation.validate_rows(
        singular,
        rows,
        mappings_dicts,
        cf_types,
        defaults=body.defaults,
        pipelines=pipelines,
    )

    # Duplicate pre-check: bulk-resolve the rows' dedupe keys against the
    # live records (via the record module's service), then count the rows
    # the import would match — the same skip/update set the run will report.
    emails, names = csv_validation.import_dedupe_keys(singular, rows, mappings_dicts)
    existing_emails: set[str] = set()
    existing_names: set[str] = set()
    if singular == "lead" and (emails or names):
        existing_emails, existing_names = await LeadService(
            session
        ).import_duplicate_keys(workspace_id=ws_id, emails=emails, names=names)
    elif singular == "account" and names:
        existing_names = await AccountService(session).import_duplicate_keys(
            workspace_id=ws_id, names=names
        )
    result["duplicate_rows"] = csv_validation.count_duplicate_rows(
        singular,
        rows,
        mappings_dicts,
        existing_emails=existing_emails,
        existing_names=existing_names,
    )
    return ImportValidateOut(**result)


@record_router.post(
    "/{record_type}/import/discard",
    status_code=204,
)
async def import_discard(
    record_type: str,
    body: ImportDiscardIn,
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    """Release a previewed upload the user abandoned without importing.

    Deletes the stored bytes and soft-deletes the temporary file-library
    entry so it stops counting against the workspace quota immediately
    (the orphan purge would otherwise only reclaim it after the TTL).
    A token whose upload was already imported (finalized) or never
    registered is a no-op — the endpoint is idempotent.
    """
    _guard_record_type(record_type)
    singular = _singular(record_type)
    _require_perm(claims, f"create:{singular}")

    ws_id = uuid.UUID(claims.workspace_id)
    _guard_upload_token(body.upload_token, ws_id)

    att_svc = AttachmentService(session)
    await att_svc.discard_import_upload(
        workspace_id=ws_id,
        storage_key=body.upload_token,
        caller_user_id=uuid.UUID(claims.sub),
    )
    await session.commit()
    return Response(status_code=204)
