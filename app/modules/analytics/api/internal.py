"""Analytics endpoints — EPIC-14, STORY-054, T9/T10.

Endpoints
---------
GET  /api/internal/analytics/overview
    Returns the full analytics overview payload.
    Permission: read:analytics:org
    Cache: Redis, 5-minute TTL per workspace+range.

GET  /api/internal/analytics/export
    Exports the analytics overview as CSV.
    Permission: read:analytics:org
    - span ≤ 90 days: SYNCHRONOUS — returns text/csv with Content-Disposition.
    - span > 90 days: enqueues a background Celery task, returns HTTP 202 with
      the Celery task id so the caller can track progress.

GET  /api/internal/analytics/export/{storage_key:path}
    Authenticated download endpoint — LOCAL BACKEND FALLBACK.
    Permission: read:analytics:org
    Serves the raw CSV bytes for a previously saved export artifact.

    Security (two-guard model):
    1. storage_key MUST start with ``{workspace_id}/`` — workspace ownership.
    2. The filename portion (last path segment) MUST contain ``analytics-export``
       — artifact-type guard to prevent serving non-analytics files
       (e.g. attachment blobs) through this endpoint.

    Why not check for "analytics-exports/" sub-directory:
    storage.save() calls _safe_filename(key_hint) which replaces "/" with "_".
    A key_hint that contains a slash loses the directory segment in the real key.
    The two-guard model above survives _safe_filename and correctly identifies
    analytics export artifacts regardless of directory structure.

    Only used when storage.public_url() returns None (local backend).
    For S3, the download URL is a presigned URL emailed directly to the user;
    this endpoint is not involved.

Span threshold:
    "span" = (resolved_end - resolved_start). If the span exceeds 90 calendar
    days the request goes asynchronous (background export + email).

Storage key format:
    {workspace_id}/{uuid7()}-analytics-export-{range_}.csv
    (key_hint="analytics-export-{range_}.csv", flat — no slashes)
    The workspace_id prefix guarantees cross-workspace isolation for the
    authenticated download endpoint.
"""

from __future__ import annotations

import datetime
import json
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request  # noqa: B008
from fastapi.responses import Response
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_db, get_redis_dep
from app.core.exceptions import AppError
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.analytics.schemas import AnalyticsOverviewOut, AnalyticsRange
from app.modules.analytics.service import AnalyticsService, render_overview_csv
from app.modules.attachment.storage import get_storage
from app.modules.auth.service import AuthService
from app.workers.tasks.analytics import export_csv

router = APIRouter(prefix="/analytics", tags=["analytics"])

_CACHE_TTL = 300  # seconds (5 minutes)

# Span threshold in days: requests spanning more than this go to the background.
_ASYNC_THRESHOLD_DAYS = 90


def _cache_key(
    workspace_id: uuid.UUID,
    range_: AnalyticsRange,
    from_: datetime.date | None,
    to: datetime.date | None,
) -> str:
    """Build a workspace-scoped cache key (tenancy rule R-08).

    Two workspaces will always have different keys because workspace_id is
    embedded as the second segment.  The from/to segments are only
    meaningful for range=custom; for all other ranges they are the string
    ``"None"``, which is safe because the service ignores them.
    """
    return f"analytics:overview:{workspace_id}:{range_}:{from_}:{to}"


def _span_days(start: datetime.datetime, end: datetime.datetime) -> float:
    """Return the span in fractional days between two UTC datetimes."""
    return (end - start).total_seconds() / 86400.0


# ---------------------------------------------------------------------------
# GET /overview
# ---------------------------------------------------------------------------


@router.get(
    "/overview",
    response_model=AnalyticsOverviewOut,
    dependencies=[require("read:analytics:org")],
)
async def get_analytics_overview(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis_dep)],
    range_: AnalyticsRange = Query(default=AnalyticsRange.thirty_d, alias="range"),  # noqa: B008
    from_: datetime.date | None = Query(default=None, alias="from"),  # noqa: B008
    to: datetime.date | None = Query(default=None),  # noqa: B008
) -> AnalyticsOverviewOut:
    """Return the analytics overview payload for the caller's workspace.

    Cache behaviour:
    - Cache hit  → deserialise and return immediately (service not called).
    - Cache miss → call AnalyticsService, serialise result, store with 300s
                   TTL, return the freshly computed payload.

    Empty workspace (no data) returns an all-zero payload with HTTP 200.
    """
    workspace_id = uuid.UUID(claims.workspace_id)
    key = _cache_key(workspace_id, range_, from_, to)

    # Check cache first.
    cached = await redis.get(key)
    if cached is not None:
        return AnalyticsOverviewOut.model_validate(json.loads(cached))

    # Cache miss — compute via service.
    svc = AnalyticsService(session)
    result = await svc.overview(workspace_id, range_, from_=from_, to=to)

    # Serialise and store; use model_dump(mode="json") so UUIDs/datetimes
    # become JSON-safe strings.
    await redis.setex(key, _CACHE_TTL, json.dumps(result.model_dump(mode="json")))

    return result


# ---------------------------------------------------------------------------
# GET /export  — synchronous (≤90 d) or async (>90 d)
# ---------------------------------------------------------------------------


@router.get(
    "/export",
    dependencies=[require("read:analytics:org")],
    # No response_model: returns either text/csv or JSON 202.
)
async def export_analytics(
    request: Request,
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    range_: AnalyticsRange = Query(default=AnalyticsRange.thirty_d, alias="range"),  # noqa: B008
    from_: datetime.date | None = Query(default=None, alias="from"),  # noqa: B008
    to: datetime.date | None = Query(default=None),  # noqa: B008
) -> Response:
    """Export the analytics overview as CSV.

    span ≤ 90 days:
        Compute the overview synchronously, render to CSV, return text/csv.
        Content-Disposition: attachment; filename="analytics-{range_}.csv".

    span > 90 days:
        Enqueue ``analytics.export_csv`` Celery task with the request context
        (org/workspace/user ids + range params + user email + base URL).
        Return HTTP 202 Accepted with {"task_id": "..."}.

    The span is computed from the resolved period bounds using the same
    ``_resolve_bounds`` helper used by the overview service, so that a
    range=custom with >90 days also goes to the background path.
    """
    from zoneinfo import ZoneInfo

    from app.modules.analytics.service import _resolve_bounds

    workspace_id = uuid.UUID(claims.workspace_id)
    org_id = uuid.UUID(claims.org_id)
    user_id = uuid.UUID(claims.sub)

    # Resolve UTC bounds to determine span.
    # We use UTC as the timezone for span computation here (workspace tz only
    # matters for the exact midnight anchors; the day count is what we care
    # about for the threshold check, and UTC gives a stable result).
    tz = ZoneInfo("UTC")
    now_utc = datetime.datetime.now(datetime.UTC)
    today_local = now_utc.astimezone(tz).date()
    period_start, period_end = _resolve_bounds(range_, from_, to, today_local, tz)
    span = _span_days(period_start, period_end)

    if span <= _ASYNC_THRESHOLD_DAYS:
        # ------------------------------------------------------------------
        # SYNCHRONOUS path: compute + render + return CSV directly.
        # ------------------------------------------------------------------
        svc = AnalyticsService(session)
        overview = await svc.overview(workspace_id, range_, from_=from_, to=to)
        csv_bytes = render_overview_csv(overview)
        filename = f"analytics-{range_}.csv"
        return Response(
            content=csv_bytes,
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(len(csv_bytes)),
            },
        )

    # ------------------------------------------------------------------
    # ASYNC path: enqueue the Celery task and return 202.
    # ------------------------------------------------------------------
    # Fetch the requesting user's email so the worker can send the email
    # without hitting the DB (the auth service call is cheap here).
    auth_svc = AuthService(session)
    user_email = await auth_svc.get_user_email(user_id)
    if not user_email:
        raise AppError(
            "E_NO_EMAIL",
            "Cannot export: no email address found for the requesting user.",
            status_code=422,
        )

    # Build the base URL for the local-fallback download endpoint.
    base_url = str(request.base_url).rstrip("/")

    result = export_csv.apply_async(
        kwargs={
            "organization_id": str(org_id),
            "workspace_id": str(workspace_id),
            "user_id": str(user_id),
            "range_": str(range_),
            "from_": from_.isoformat() if from_ else None,
            "to": to.isoformat() if to else None,
            "user_email": user_email,
            "base_url": base_url,
        }
    )
    return Response(
        content=json.dumps({"task_id": result.id, "status": "queued"}),
        status_code=202,
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# GET /export/{storage_key:path}  — authenticated download (local fallback)
# ---------------------------------------------------------------------------


@router.get(
    "/export/{storage_key:path}",
    dependencies=[require("read:analytics:org")],
)
async def download_export(
    storage_key: str,
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
) -> Response:
    """Stream a previously saved analytics CSV export back to the caller.

    LOCAL BACKEND FALLBACK ONLY.
    For S3, the export task emails a presigned URL directly and this endpoint
    is never called.  For the local backend (development / self-hosted),
    public_url() returns None so the task emails a link to this endpoint.

    Security (two-guard model — matches the real key shape from storage.save()):
    Guard 1 — workspace ownership:
        storage_key MUST start with ``{workspace_id}/``.
        Prevents one workspace from downloading another workspace's artifact.

    Guard 2 — artifact-type:
        The filename portion (last segment after "/") MUST contain the token
        ``analytics-export``.  This blocks serving attachment blobs or other
        artifact types through this endpoint.

    Why we check the filename token, not a sub-directory path:
        storage.save() runs key_hint through _safe_filename() which replaces
        "/" with "_".  A key_hint with a slash in it (e.g. "analytics-exports/
        analytics-30d.csv") would produce the filename
        "analytics-exports_analytics-30d.csv" — the directory segment is lost.
        We therefore use a flat key_hint "analytics-export-{range_}.csv" whose
        token "analytics-export" survives _safe_filename unchanged, and guard
        on that token in the filename portion of the real key.

    Cleanup note:
    - Artifacts are not deleted by this endpoint.  A separate cleanup job
      (or cron task) should identify analytics export files by name (contains
      "analytics-export") and prune those older than 24 h.
    """
    workspace_id = claims.workspace_id

    # Guard 1: workspace ownership — key must be prefixed with caller's workspace_id.
    if not storage_key.startswith(f"{workspace_id}/"):
        raise AppError(
            "E_FORBIDDEN",
            "The requested export artifact does not belong to your workspace.",
            status_code=403,
        )

    # Guard 2: artifact-type — filename portion must contain the analytics-export token.
    # The real key shape is: {workspace_id}/{uuid7}-analytics-export-{range_}.csv
    # _safe_filename preserves "analytics-export" (only alphanumeric/dot/hyphen/underscore kept).
    filename_part = storage_key.rsplit("/", 1)[-1]
    if "analytics-export" not in filename_part:
        raise AppError(
            "E_FORBIDDEN",
            "The requested key is not an analytics export artifact.",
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

    # filename_part already computed above for Guard 2 — reuse it.
    filename = filename_part

    return Response(
        content=data,
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(len(data)),
        },
    )
