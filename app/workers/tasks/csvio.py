"""Celery tasks for CSV import and export — EPIC-18, STORY-067/068.

Task inventory
--------------
csvio.export        — Export CRM records to a CSV file stored in storage.
csvio.import        — Import CRM records from a CSV file stored in storage.

Worker rules (CRITICAL — project convention, same as analytics/search tasks):
- ``worker_session_factory`` (NullPool) ONLY — NEVER ``async_session_factory``.
- ``token = set_rls_bypass(True)`` before work; ``reset_rls_context(token)`` in
  ``finally``.
- ``apply_session_rls(session, RlsContext(..., bypass=False))`` called INSIDE
  each transaction (SET LOCAL does not survive the asyncio.run boundary).
- Tasks are sync wrappers calling ``asyncio.run(_*_async(...))``.

Storage key format (flat key_hint — no slashes):
    Export:   key_hint = ``csv-export-{record_type}.csv``
              real key = ``{workspace_id}/{uuid7}-csv-export-{record_type}.csv``
    Import:   key_hint = ``csv-import-result-{record_type}.csv``
              real key = ``{workspace_id}/{uuid7}-csv-import-result-{record_type}.csv``

Download-endpoint guards (see csvio/api/internal.py download_csv_job):
    1. key starts with ``{workspace_id}/``      (workspace ownership)
    2. filename contains ``csv-export``          (export artifact)
       OR ``csv-import-result``                  (import result artifact)

Module boundary rule:
    Workers MAY import service classes from any module.
    Workers MUST NOT import other modules' ORM models or repositories.
    Per-module import_row() handles its own create + CF/tag writes.

Custom-field value rendering:
    Scalar values → str; lists → ";"-joined; dict/None → "".
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import uuid

import app.db.models  # noqa: F401 — ensures all ORM models are registered before any mapper is used
from app.core.csv_normalize import region_from_locale, split_tags
from app.core.csv_utils import csv_safe
from app.db.rls import RlsContext, apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.modules.attachment.storage import get_storage
from app.modules.csvio import mapping as csv_mapping
from app.modules.csvio import parsing as csv_parsing
from app.modules.csvio.service import CsvJobService
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _render_cf_value(value) -> str:  # noqa: ANN001
    """Render a custom-field JSONB value to a plain string for CSV export."""
    if value is None:
        return ""
    if isinstance(value, list):
        return ";".join(str(v) for v in value)
    if isinstance(value, dict):
        import json
        return json.dumps(value)
    return str(value)


async def _mark_job_failed(job_id: str, workspace_id: str, message: str) -> None:
    """Record a failure on the job row, unless it already reached a final state."""
    job_uuid = uuid.UUID(job_id)
    ws_uuid = uuid.UUID(workspace_id)
    async with worker_session_factory() as session, session.begin():
        await apply_session_rls(session, RlsContext(bypass=True))
        svc = CsvJobService(session)
        job = await svc.get_job(job_uuid, ws_uuid)
        if job.status in ("completed", "failed"):
            return
        await svc.mark_failed(job_uuid, ws_uuid, message)


class CsvJobTask(celery_app.Task):
    """A task that always leaves its job row in a terminal state.

    The task body marks the job failed for errors it can see. It cannot see an
    error raised while Celery binds the arguments — an unexpected keyword from
    an API newer than this worker, say — because the body never runs. That left
    the job at 'pending' forever, still claiming to be queued.

    ``on_failure`` fires after the final attempt, so a retried task is recorded
    once, when it truly gives up.
    """

    def on_failure(self, exc, task_id, args, kwargs, einfo) -> None:  # noqa: ANN001
        job_id = kwargs.get("job_id")
        workspace_id = kwargs.get("workspace_id")
        if not job_id or not workspace_id:
            # Called positionally, or too broken to place. Nothing to update.
            logger.error("%s: failed with no job to mark: %s", self.name, exc)
            return

        token = set_rls_bypass(True)
        try:
            asyncio.run(_mark_job_failed(job_id, workspace_id, f"{type(exc).__name__}: {exc}"))
        except Exception:  # noqa: BLE001
            logger.exception("%s: could not mark job %s failed", self.name, job_id)
        finally:
            reset_rls_context(token)


def _safe_cells(cells) -> list[str]:  # noqa: ANN001
    """Stringify a CSV row and neutralise formula-injection in every cell.

    Exported cells carry user-supplied record data, so a lead named
    ``=cmd|'/c calc'!A1`` would otherwise open as a live formula in Excel.
    """
    out: list[str] = []
    for cell in cells:
        if cell is None:
            out.append("")
        else:
            out.append(csv_safe(cell if isinstance(cell, str) else str(cell)))
    return out


def _get_service(singular: str, session):  # noqa: ANN001, ANN202
    """Return the appropriate per-module service for the given singular record type."""
    if singular == "lead":
        from app.modules.lead.service import LeadService
        return LeadService(session)
    if singular == "account":
        from app.modules.account.service import AccountService
        return AccountService(session)
    if singular == "deal":
        from app.modules.deal.service import DealService
        return DealService(session)
    raise ValueError(f"Unknown record type: {singular!r}")


# ---------------------------------------------------------------------------
# Task 1: csvio.export
# ---------------------------------------------------------------------------


@celery_app.task(
    name="csvio.export",
    base=CsvJobTask,
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def export_csv(
    self,
    *,
    job_id: str,
    organization_id: str,
    workspace_id: str,
    user_id: str,
    record_type: str,
    ids: list[str] | None,
    include_custom_fields: bool,
    include_tags: bool,
) -> dict:
    """Export CRM records to a workspace-scoped CSV file.

    Args passed as strings from the endpoint (JSON-serialisable).
    ``ids`` is None for all-records export, or a list of UUID strings.
    """
    return asyncio.run(
        _export_csv_async(
            job_id=job_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            user_id=user_id,
            record_type=record_type,
            ids=ids,
            include_custom_fields=include_custom_fields,
            include_tags=include_tags,
            task=self,
        )
    )


async def _export_csv_async(
    *,
    job_id: str,
    organization_id: str,
    workspace_id: str,
    user_id: str,
    record_type: str,
    ids: list[str] | None,
    include_custom_fields: bool,
    include_tags: bool,
    task,
) -> dict:
    job_uuid = uuid.UUID(job_id)
    org_uuid = uuid.UUID(organization_id)
    ws_uuid = uuid.UUID(workspace_id)
    user_uuid = uuid.UUID(user_id)
    ids_uuid: list[uuid.UUID] | None = (
        [uuid.UUID(i) for i in ids] if ids is not None else None
    )

    rls_ctx = RlsContext(
        organization_id=org_uuid,
        workspace_id=ws_uuid,
        user_id=user_uuid,
        bypass=False,
    )

    token = set_rls_bypass(True)
    try:
        # Step 1: mark_running.
        async with worker_session_factory() as session, session.begin():
            await apply_session_rls(session, rls_ctx)
            await CsvJobService(session).mark_running(job_uuid, ws_uuid)

        # Step 2: Build header, collect CF defs and stream rows in one txn.
        async with worker_session_factory() as session, session.begin():
            await apply_session_rls(session, rls_ctx)

            svc = _get_service(record_type, session)
            builtin_header: list[str] = svc.export_columns()

            # Custom-field definitions (ordered list of (field_id, label)).
            cf_defs: list[tuple[uuid.UUID, str]] = []
            if include_custom_fields:
                from app.modules.custom_field.service import CustomFieldService

                cf_list = await CustomFieldService(session).list_fields(
                    workspace_id=ws_uuid, applies_to=record_type, limit=500
                )
                cf_defs = [(f.id, f.name) for f in cf_list.items]

            header = list(builtin_header)
            for _fid, label in cf_defs:
                header.append(label)
            if include_tags:
                header.append("tags")

            buf = io.StringIO()
            writer = csv.writer(buf)
            # Custom-field labels are user-supplied, so the header needs the same
            # formula-injection guard as the cells.
            writer.writerow(_safe_cells(header))
            total = 0

            async for record_id, builtin_cells in svc.iter_export(
                workspace_id=ws_uuid, ids=ids_uuid
            ):
                row = list(builtin_cells)

                # Append custom-field values in header order.
                if cf_defs:
                    from app.modules.custom_field.service import CustomFieldService

                    cf_svc = CustomFieldService(session)
                    cf_values_list = await cf_svc.get_record_values(
                        workspace_id=ws_uuid,
                        record_kind=record_type,
                        record_id=record_id,
                    )
                    val_map: dict[uuid.UUID, str] = {
                        out.field.id: _render_cf_value(out.value)
                        for out in cf_values_list
                    }
                    for fid, _label in cf_defs:
                        row.append(val_map.get(fid, ""))

                # Append tags column.
                if include_tags:
                    from app.modules.tag.service import TagService

                    tags = await TagService(session).get_record_tags(
                        workspace_id=ws_uuid,
                        record_kind=record_type,
                        record_id=record_id,
                    )
                    row.append(";".join(t.name for t in tags))

                writer.writerow(_safe_cells(row))
                total += 1

        # Step 3: Persist CSV to storage.
        csv_bytes = buf.getvalue().encode("utf-8")
        storage = get_storage()
        key_hint = f"csv-export-{record_type}.csv"
        storage_key = storage.save(str(ws_uuid), key_hint, csv_bytes, "text/csv")

        if not storage_key.startswith(f"{workspace_id}/"):
            raise RuntimeError(
                f"Storage key {storage_key!r} not prefixed with workspace_id {workspace_id!r}"
            )

        # Step 4: mark_completed + set result key.
        async with worker_session_factory() as session, session.begin():
            await apply_session_rls(session, rls_ctx)
            csv_svc = CsvJobService(session)
            await csv_svc.set_result_key(job_uuid, ws_uuid, storage_key)
            await csv_svc.mark_completed(
                job_uuid,
                ws_uuid,
                total=total,
                processed=total,
                created=0,
                updated=0,
                skipped=0,
                error=0,
            )

        logger.info(
            "csvio.export: completed job_id=%s record_type=%s total=%d storage_key=%s",
            job_id,
            record_type,
            total,
            storage_key,
        )
        return {"storage_key": storage_key, "rows": total}

    except Exception as exc:
        logger.exception(
            "csvio.export: error job_id=%s record_type=%s: %s",
            job_id,
            record_type,
            exc,
        )
        # Best-effort: mark job failed before retry.
        try:
            async with worker_session_factory() as s2, s2.begin():
                await apply_session_rls(
                    s2,
                    RlsContext(bypass=True),
                )
                await CsvJobService(s2).mark_failed(job_uuid, ws_uuid, str(exc))
        except Exception:  # noqa: BLE001
            logger.exception("csvio.export: could not mark job failed")
        raise task.retry(exc=exc) from exc
    finally:
        reset_rls_context(token)


# ---------------------------------------------------------------------------
# Task 2: csvio.import
# ---------------------------------------------------------------------------


@celery_app.task(
    name="csvio.import",
    base=CsvJobTask,
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def import_run(
    self,
    *,
    job_id: str,
    organization_id: str,
    workspace_id: str,
    user_id: str,
    record_type: str,
    upload_token: str,
    mappings: list[dict],
    dedupe_on_match: str,
    defaults: dict,
    no_header: bool = False,
    sheet: str | None = None,
    row_edits: dict | None = None,
    deleted_rows: list | None = None,
) -> dict:
    """Import CRM records from a previously uploaded CSV file.

    Processes rows in batches of 1000 per transaction.  Produces a per-row
    result CSV (columns: line,status,record_id,error_message) stored in
    workspace-scoped storage.  The import is audit-logged on completion.

    ``row_edits`` ({row_number: {csv_column: new value}}, keys arrive as
    strings over the celery JSON wire) and ``deleted_rows`` come from the
    wizard's Validate step and are applied before mapping.
    """
    return asyncio.run(
        _import_run_async(
            job_id=job_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            user_id=user_id,
            record_type=record_type,
            upload_token=upload_token,
            mappings=mappings,
            dedupe_on_match=dedupe_on_match,
            defaults=defaults,
            no_header=no_header,
            sheet=sheet,
            row_edits=row_edits,
            deleted_rows=deleted_rows,
            task=self,
        )
    )


_IMPORT_BATCH_SIZE = 1000

# record_type (singular) -> list page the completion notification links to.
_IMPORT_DEEP_LINKS = {
    "lead": "/leads/list",
    "account": "/accounts/list",
    "deal": "/deals/list",
}


async def _import_run_async(
    *,
    job_id: str,
    organization_id: str,
    workspace_id: str,
    user_id: str,
    record_type: str,
    upload_token: str,
    mappings: list[dict],
    dedupe_on_match: str,
    defaults: dict,
    no_header: bool = False,
    sheet: str | None = None,
    row_edits: dict | None = None,
    deleted_rows: list | None = None,
    task,
) -> dict:
    job_uuid = uuid.UUID(job_id)
    org_uuid = uuid.UUID(organization_id)
    ws_uuid = uuid.UUID(workspace_id)
    user_uuid = uuid.UUID(user_id)

    rls_ctx = RlsContext(
        organization_id=org_uuid,
        workspace_id=ws_uuid,
        user_id=user_uuid,
        bypass=False,
    )

    token = set_rls_bypass(True)
    try:
        # Step 1: mark_running, and work out where a previous attempt got to.
        #
        # Celery re-runs this task from the top on retry. Each batch commits its
        # rows and its progress counts in ONE transaction, so job.processed is
        # exactly the number of rows already durably imported. Resuming after
        # them is what makes a retry safe: leads and accounts would be caught by
        # dedupe, but deals never dedupe and would be inserted twice.
        async with worker_session_factory() as session, session.begin():
            await apply_session_rls(session, rls_ctx)
            job = await CsvJobService(session).mark_running(job_uuid, ws_uuid)
            resume_from = job.processed
            resumed_counters = {
                "created": job.created,
                "updated": job.updated,
                "skipped": job.skipped,
                "error": job.error,
            }
            # The country a bare, local-format phone number belongs to.
            from sqlalchemy import select

            from app.modules.organization.models import Workspace

            locale = await session.scalar(
                select(Workspace.locale).where(Workspace.id == ws_uuid)
            )
            default_region = region_from_locale(locale)

        # Step 2: Load file from storage.
        storage = get_storage()
        content = storage.open(upload_token)
        # Derive file type from the storage key extension set during preview upload.
        _is_xlsx = upload_token.lower().endswith(".xlsx")

        # Step 3: Partition mappings.
        builtin_map, custom_map, tag_cols = csv_mapping.split_targets(mappings)

        # Step 4: Iterate rows in batches of 1000.
        result_rows: list[list[str]] = []
        counters = dict(resumed_counters)
        processed = resume_from

        # Materialise all rows first (file is small enough; bounded by 10MB upload cap).
        # Validate-step fixes: drop deleted rows, overlay cell edits.
        _deleted = {int(x) for x in (deleted_rows or [])}
        _edits = {int(k): v for k, v in (row_edits or {}).items()}
        all_rows = []
        for _line_no, _row in csv_parsing.iter_rows(
            content, xlsx=_is_xlsx, no_header=no_header, sheet=sheet
        ):
            if _line_no in _deleted:
                continue
            if _line_no in _edits:
                _row = {**_row, **_edits[_line_no]}
            all_rows.append((_line_no, _row))

        # Rows a previous attempt already committed. Their individual outcomes
        # were never persisted, so the result CSV records them as skipped by
        # THIS attempt rather than inventing a status; the job counters carry
        # the real totals across attempts.
        if resume_from:
            already_done, all_rows = all_rows[:resume_from], all_rows[resume_from:]
            result_rows.extend(
                [str(line_no), "skipped", "", "already imported by an earlier attempt"]
                for line_no, _row in already_done
            )
            logger.warning(
                "csvio.import job=%s resuming after %d rows already imported",
                job_id,
                resume_from,
            )

        batch_start = 0
        while batch_start < len(all_rows):
            batch = all_rows[batch_start: batch_start + _IMPORT_BATCH_SIZE]
            batch_start += _IMPORT_BATCH_SIZE

            async with worker_session_factory() as session, session.begin():
                await apply_session_rls(session, rls_ctx)
                svc = _get_service(record_type, session)

                for line_no, row_dict in batch:
                    # Map builtin fields.
                    values: dict[str, str] = {
                        field: row_dict.get(col, "")
                        for col, field in builtin_map.items()
                    }

                    # Map custom fields: {cf_id: raw_value}.
                    cf_dict: dict[str, str] = {
                        cf_id: row_dict.get(col, "")
                        for col, cf_id in custom_map.items()
                        if row_dict.get(col)
                    }

                    # Map tags: several columns may feed the tag list, so split
                    # them together — de-duplication has to span all of them.
                    tag_names = split_tags(
                        ";".join(row_dict.get(col, "") for col in tag_cols)
                    )

                    # Use a savepoint per row so a DB error on one row rolls back
                    # only that row's savepoint — the outer batch transaction stays open.
                    try:
                        async with session.begin_nested():
                            row_status, rid, err = await svc.import_row(
                                values,
                                organization_id=org_uuid,
                                workspace_id=ws_uuid,
                                owner_user_id=user_uuid,
                                dedupe_on_match=dedupe_on_match,
                                defaults=defaults,
                                custom_fields=cf_dict if cf_dict else None,
                                tags=tag_names if tag_names else None,
                                default_region=default_region,
                            )
                    except Exception as row_exc:  # noqa: BLE001
                        row_status, rid, err = "error", None, str(row_exc)

                    counters[row_status] = counters.get(row_status, 0) + 1
                    processed += 1
                    result_rows.append([
                        str(line_no),
                        row_status,
                        str(rid) if rid else "",
                        err or "",
                    ])

                # Update job progress after each batch.
                await CsvJobService(session).set_counts(
                    job_uuid,
                    ws_uuid,
                    processed=processed,
                    created=counters["created"],
                    updated=counters["updated"],
                    skipped=counters["skipped"],
                    error=counters["error"],
                )

        # Step 5: Build result CSV.
        result_buf = io.StringIO()
        result_writer = csv.writer(result_buf)
        result_writer.writerow(["line", "status", "record_id", "error_message"])
        # error_message can echo user-supplied cell values.
        result_writer.writerows(_safe_cells(r) for r in result_rows)
        result_bytes = result_buf.getvalue().encode("utf-8")

        key_hint = f"csv-import-result-{record_type}.csv"
        result_key = storage.save(str(ws_uuid), key_hint, result_bytes, "text/csv")

        if not result_key.startswith(f"{workspace_id}/"):
            raise RuntimeError(
                f"Result storage key {result_key!r} not prefixed with workspace_id {workspace_id!r}"
            )

        # Step 6: mark_completed + set result key.
        async with worker_session_factory() as session, session.begin():
            await apply_session_rls(session, rls_ctx)
            csv_svc = CsvJobService(session)
            await csv_svc.set_result_key(job_uuid, ws_uuid, result_key)
            await csv_svc.mark_completed(
                job_uuid,
                ws_uuid,
                total=processed,
                processed=processed,
                created=counters["created"],
                updated=counters["updated"],
                skipped=counters["skipped"],
                error=counters["error"],
            )

        # Step 6.5: notify the initiating user (in-app bell + realtime via the
        # fanout worker) — the wizard may be closed / the user on another page.
        try:
            async with worker_session_factory() as session, session.begin():
                await apply_session_rls(session, rls_ctx)
                from app.modules.notification.service import NotificationService

                job_row = await CsvJobService(session).get_job(job_uuid, ws_uuid)
                notif_ids = await NotificationService(session).create(
                    event_kind="csv.import_completed",
                    payload={
                        "record_type": record_type,
                        "name": job_row.name,
                        "total": processed,
                        "created": counters["created"],
                        "updated": counters["updated"],
                        "skipped": counters["skipped"],
                        "error": counters["error"],
                    },
                    recipients=[user_uuid],
                    channels=["in_app", "push"],
                    dedup_key=f"csv.import_completed:{job_id}",
                    workspace_id=ws_uuid,
                    deep_link=_IMPORT_DEEP_LINKS.get(record_type),
                )
            # POST-COMMIT: fan out only after the notification rows are durable.
            if notif_ids:
                from app.modules.notification.service import enqueue_fanout

                enqueue_fanout(notif_ids)
        except Exception:  # noqa: BLE001
            logger.exception("csvio.import: completion notification failed (non-fatal)")

        # Step 7: Audit log the import.
        try:
            async with worker_session_factory() as session, session.begin():
                await apply_session_rls(
                    session,
                    RlsContext(bypass=True),
                )
                from app.modules.audit_log.service import AuditLogService

                await AuditLogService(session).record(
                    action="CSV_IMPORT",
                    organization_id=org_uuid,
                    user_id=user_uuid,
                    resource_type=record_type,
                    resource_id=str(job_uuid),
                    metadata={
                        "total": processed,
                        "created": counters["created"],
                        "updated": counters["updated"],
                        "skipped": counters["skipped"],
                        "error": counters["error"],
                        "record_type": record_type,
                    },
                )
        except Exception:  # noqa: BLE001
            logger.exception("csvio.import: audit log failed (non-fatal)")

        logger.info(
            "csvio.import: completed job_id=%s record_type=%s processed=%d "
            "created=%d updated=%d skipped=%d error=%d",
            job_id,
            record_type,
            processed,
            counters["created"],
            counters["updated"],
            counters["skipped"],
            counters["error"],
        )
        return {
            "result_key": result_key,
            "processed": processed,
            **counters,
        }

    except Exception as exc:
        logger.exception(
            "csvio.import: error job_id=%s record_type=%s: %s",
            job_id,
            record_type,
            exc,
        )
        try:
            async with worker_session_factory() as s2, s2.begin():
                await apply_session_rls(s2, RlsContext(bypass=True))
                await CsvJobService(s2).mark_failed(job_uuid, ws_uuid, str(exc))
        except Exception:  # noqa: BLE001
            logger.exception("csvio.import: could not mark job failed")

        # Final attempt only (a retry may still succeed) — tell the user.
        if task.request.retries >= (task.max_retries or 0):
            try:
                async with worker_session_factory() as s3, s3.begin():
                    await apply_session_rls(s3, rls_ctx)
                    from app.modules.notification.service import NotificationService

                    notif_ids = await NotificationService(s3).create(
                        event_kind="csv.import_failed",
                        payload={"record_type": record_type, "reason": str(exc)[:500]},
                        recipients=[user_uuid],
                        channels=["in_app", "push"],
                        dedup_key=f"csv.import_failed:{job_id}",
                        workspace_id=ws_uuid,
                        deep_link=_IMPORT_DEEP_LINKS.get(record_type),
                    )
                if notif_ids:
                    from app.modules.notification.service import enqueue_fanout

                    enqueue_fanout(notif_ids)
            except Exception:  # noqa: BLE001
                logger.exception("csvio.import: failure notification failed (non-fatal)")

        raise task.retry(exc=exc) from exc
    finally:
        reset_rls_context(token)
