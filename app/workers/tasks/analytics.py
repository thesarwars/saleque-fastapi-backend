"""Celery task: background CSV export of the analytics overview (EPIC-14, STORY-054, T10).

Triggered by GET /api/internal/analytics/export when the requested span > 90 days.

Worker rules (CRITICAL — enforced per project convention):
- Uses ``worker_session_factory`` (NullPool), NEVER ``async_session_factory``.
- Calls ``apply_session_rls(session, RlsContext(...))`` INSIDE the transaction
  because SET LOCAL is not inherited across the ``asyncio.run`` boundary.
- The org / workspace / user ids are passed in the task payload from the
  request context (read off the authenticated claims in the endpoint).

Storage key format (IMPORTANT — no slashes in key_hint):
    key_hint = ``analytics-export-{range_}.csv``   (flat, no directory separator)
    real key = ``{workspace_id}/{uuid7()}-analytics-export-{range_}.csv``
               produced by LocalStorage/S3Storage.save() via _safe_filename()

Why no slashes in key_hint:
    storage.save() calls _safe_filename(key_hint) which replaces "/" with "_",
    so a hint like "analytics-exports/analytics-30d.csv" becomes the filename
    "analytics-exports_analytics-30d.csv" — losing the intended sub-directory.
    A flat hint with a distinctive prefix token ("analytics-export") survives
    _safe_filename unchanged and lets the download endpoint guard reliably on
    the token without depending on a path segment that storage.save() cannot
    produce.

Download-endpoint guard (see analytics/api/internal.py download_export):
    1. key must start with ``{workspace_id}/``  (workspace ownership)
    2. the filename portion (after the last "/") must contain ``analytics-export``
       (artifact-type guard — prevents serving attachment or other artifact keys)

Cross-workspace isolation:
    The workspace_id prefix in the real key ensures one workspace's artifact
    cannot be downloaded by a different workspace (guard #1 above).

Link strategy:
- S3 backend  → ``storage.public_url()`` returns a short-expiry presigned URL.
              → email the presigned URL directly.
- Local backend → ``storage.public_url()`` returns ``None``.
              → email the link to the authenticated-download endpoint instead
                (``/api/internal/analytics/export/{storage_key}``).

Artifact TTL / cleanup note:
- S3 presign expiry is set to ``S3_PRESIGN_EXPIRY_SECONDS`` from settings (default 3600 s).
  The S3 object itself is not deleted automatically; a separate lifecycle rule on the
  bucket should prune objects after 24 h (match on key containing "analytics-export").
- Local backend: keys are named with a uuid7 (time-sortable). A future cleanup job
  can scan the storage root and prune files whose name contains "analytics-export"
  and whose mtime is older than 24 h.
  No cleanup is implemented here; this comment is the designated cleanup hook.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import uuid

from app.core.config import get_settings
from app.db.rls import RlsContext, apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.integrations.email import send_email
from app.modules.analytics.schemas import AnalyticsRange
from app.modules.analytics.service import AnalyticsService, render_overview_csv
from app.modules.attachment.storage import get_storage
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Celery task entry point
# ---------------------------------------------------------------------------


@celery_app.task(
    name="analytics.export_csv",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def export_csv(
    self,
    *,
    organization_id: str,
    workspace_id: str,
    user_id: str,
    range_: str,
    from_: str | None,
    to: str | None,
    user_email: str,
    base_url: str,
) -> dict:
    """Render the analytics overview as CSV and email a download link.

    Parameters passed from the request context:
    - organization_id, workspace_id, user_id: for RLS inside the worker.
    - range_, from_, to: analytics period.
    - user_email: address to send the download link to.
    - base_url: root URL used to build the fallback download endpoint URL.
    """
    return asyncio.run(
        _export_csv_async(
            organization_id=organization_id,
            workspace_id=workspace_id,
            user_id=user_id,
            range_=range_,
            from_=from_,
            to=to,
            user_email=user_email,
            base_url=base_url,
            task=self,
        )
    )


# ---------------------------------------------------------------------------
# Async implementation
# ---------------------------------------------------------------------------


async def _export_csv_async(
    *,
    organization_id: str,
    workspace_id: str,
    user_id: str,
    range_: str,
    from_: str | None,
    to: str | None,
    user_email: str,
    base_url: str,
    task,
) -> dict:
    from_date = datetime.date.fromisoformat(from_) if from_ else None
    to_date = datetime.date.fromisoformat(to) if to else None
    ws_uuid = uuid.UUID(workspace_id)
    org_uuid = uuid.UUID(organization_id)
    user_uuid = uuid.UUID(user_id)
    range_enum = AnalyticsRange(range_)

    # Set RLS bypass for the context var (mirrors notifications/search tasks).
    token = set_rls_bypass(True)
    try:
        async with worker_session_factory() as session, session.begin():
            # CRITICAL: apply RLS inside the transaction — SET LOCAL does not
            # survive across asyncio.run boundaries (ADR-0005).
            rls_ctx = RlsContext(
                organization_id=org_uuid,
                workspace_id=ws_uuid,
                user_id=user_uuid,
                bypass=False,
            )
            await apply_session_rls(session, rls_ctx)

            svc = AnalyticsService(session)
            overview = await svc.overview(ws_uuid, range_enum, from_=from_date, to=to_date)

        # ------------------------------------------------------------------
        # Render CSV outside the transaction (pure computation).
        # ------------------------------------------------------------------
        csv_bytes = render_overview_csv(overview)

        # ------------------------------------------------------------------
        # Persist to storage.
        #
        # key_hint is a FLAT filename — no slashes — so that _safe_filename()
        # preserves the "analytics-export" token.  The real storage key becomes:
        #   {workspace_id}/{uuid7}-analytics-export-{range_}.csv
        # The download endpoint guards on this token (see download_export).
        # ------------------------------------------------------------------
        storage = get_storage()
        key_hint = f"analytics-export-{range_}.csv"
        storage_key = storage.save(
            workspace_id,
            key_hint,
            csv_bytes,
            "text/csv",
        )
        logger.info(
            "analytics.export_csv: saved storage_key=%s workspace_id=%s",
            storage_key,
            workspace_id,
        )

        # Verify the key is workspace-prefixed (safety assertion).
        if not storage_key.startswith(f"{workspace_id}/"):
            raise RuntimeError(
                f"Storage key {storage_key!r} is not prefixed with workspace_id {workspace_id!r}"
            )

        # ------------------------------------------------------------------
        # Resolve download URL.
        # S3  → presigned URL (short TTL from settings.s3_presign_expiry_seconds).
        # Local → authenticated API endpoint (local-fallback path).
        # ------------------------------------------------------------------
        public = storage.public_url(storage_key)
        if public is not None:
            download_url = public
            link_note = "This link expires in 1 hour."
        else:
            # Local-fallback: point to the authenticated download endpoint.
            # The endpoint verifies the storage_key is workspace-prefixed and
            # belongs to the calling workspace before streaming bytes.
            clean_base = base_url.rstrip("/")
            download_url = f"{clean_base}/api/internal/analytics/export/{storage_key}"
            link_note = (
                "Please sign in to Saleque to access this link (it requires authentication)."
            )

        # ------------------------------------------------------------------
        # Email the link.
        # The email integration has NO attachment param — we embed the URL in
        # the body per the spec. No attachment rows are created.
        # ------------------------------------------------------------------
        settings = get_settings()
        subject = f"Your Saleque analytics export ({range_}) is ready"
        html_body = (
            "<p>Your analytics CSV export has been generated.</p>"
            f'<p><a href="{download_url}">Download CSV</a></p>'
            f"<p>{link_note}</p>"
            "<p>If you did not request this export, you can ignore this email.</p>"
        )
        text_body = (
            "Your analytics CSV export has been generated.\n\n"
            f"Download: {download_url}\n\n"
            f"{link_note}"
        )
        send_email(
            settings,
            to=user_email,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
        )
        logger.info(
            "analytics.export_csv: emailed download link to %s storage_key=%s",
            user_email,
            storage_key,
        )

        return {"storage_key": storage_key, "emailed_to": user_email}

    except Exception as exc:
        logger.exception(
            "analytics.export_csv: error workspace_id=%s range=%s: %s",
            workspace_id,
            range_,
            exc,
        )
        raise task.retry(exc=exc) from exc
    finally:
        reset_rls_context(token)
