"""Audit log internal API (EPIC-16, STORY-062).

Endpoints
---------
GET /api/internal/audit-log
    Returns a cursor-paginated list of audit log entries for the caller's org.
    Supports ?format=csv for CSV export.
    Permission: read:audit_log:org

Real → spec field name mapping applied in the response:
    user_id        → actor_user_id
    action         → event_kind
    resource_type  → target_kind
    resource_id    → target_id
    metadata_json  → payload
    ip_address     → actor_ip

Org-scoping:
    RLS policy ``audit_log_isolation`` filters rows to organization_id =
    current_setting('app.organization_id') at the DB level.  The query
    also passes organization_id explicitly to use the composite indexes
    added in migration 022 (ix_audit_log_org_created, ix_audit_log_org_action_created).
"""

from __future__ import annotations

import csv
import datetime
import io
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.csv_utils import csv_safe
from app.core.dependencies import get_access_claims, get_db
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.audit_log.schemas import AuditLogListOut
from app.modules.audit_log.service import AuditLogService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/audit-log", tags=["audit-log"])

# Internal page size used when streaming all rows for a CSV export.
_CSV_PAGE_SIZE = 200

_CSV_HEADERS = [
    "id",
    "organization_id",
    "actor_user_id",
    "event_kind",
    "target_kind",
    "target_id",
    "payload",
    "actor_ip",
    "created_at",
]


def _ensure_utc(dt: datetime.datetime | None) -> datetime.datetime | None:
    """Attach UTC timezone to a naive datetime, leave tz-aware datetimes unchanged."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt


# ---------------------------------------------------------------------------
# GET /audit-log
# ---------------------------------------------------------------------------


@router.get(
    "",
    response_model=AuditLogListOut,
    dependencies=[require("read:audit_log:org")],
)
async def list_audit_log(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    actor_user_id: uuid.UUID | None = Query(default=None),
    event_kind: str | None = Query(default=None),
    date_from: datetime.datetime | None = Query(default=None),
    date_to: datetime.datetime | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    format: str | None = Query(default=None),
) -> AuditLogListOut | StreamingResponse:
    """List audit log entries for the caller's organisation.

    Filters:
        actor_user_id  — restrict to events by a specific user (real: user_id)
        event_kind     — restrict to a specific action (real: action)
        date_from      — earliest created_at (inclusive); naive datetimes are
                         treated as UTC
        date_to        — latest created_at (inclusive); naive datetimes are
                         treated as UTC
        cursor         — opaque pagination cursor
        limit          — page size (1–200, default 50)
        format         — pass "csv" to receive a text/csv download instead

    When ``format=csv`` is passed the full matching result set is returned
    as a CSV download by paging through all rows via the keyset cursor.
    Pagination params (cursor/limit) are ignored for CSV exports.

    Org-scoping: enforced at two layers —
      1. RLS policy ``audit_log_isolation`` at the database level.
      2. Explicit ``organization_id`` filter in the query to use composite indexes.
    """
    org_id = uuid.UUID(claims.org_id)
    svc = AuditLogService(session)

    # Normalise date bounds to UTC-aware so comparisons against the tz-aware
    # created_at column behave correctly.
    date_from_utc = _ensure_utc(date_from)
    date_to_utc = _ensure_utc(date_to)

    if format == "csv":
        return await _csv_export(
            svc=svc,
            org_id=org_id,
            actor_user_id=actor_user_id,
            event_kind=event_kind,
            date_from=date_from_utc,
            date_to=date_to_utc,
        )

    return await svc.list_events(
        organization_id=org_id,
        actor_user_id=actor_user_id,
        event_kind=event_kind,
        date_from=date_from_utc,
        date_to=date_to_utc,
        cursor=cursor,
        limit=limit,
    )


# ---------------------------------------------------------------------------
# CSV export helper
# ---------------------------------------------------------------------------


async def _csv_export(
    *,
    svc: AuditLogService,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    event_kind: str | None,
    date_from: datetime.datetime | None,
    date_to: datetime.datetime | None,
) -> StreamingResponse:
    """Render ALL matching audit log rows as a CSV StreamingResponse.

    Pages through the full result set using the keyset cursor so no rows are
    silently omitted.  Each page uses _CSV_PAGE_SIZE rows; there is no hard
    row cap and no silent truncation.
    """
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_CSV_HEADERS, extrasaction="ignore")
    writer.writeheader()

    cursor: str | None = None
    while True:
        result = await svc.list_events(
            organization_id=org_id,
            actor_user_id=actor_user_id,
            event_kind=event_kind,
            date_from=date_from,
            date_to=date_to,
            cursor=cursor,
            limit=_CSV_PAGE_SIZE,
        )

        for entry in result.items:
            writer.writerow(
                {
                    "id": str(entry.id),
                    "organization_id": str(entry.organization_id) if entry.organization_id else "",
                    "actor_user_id": str(entry.actor_user_id) if entry.actor_user_id else "",
                    "event_kind": csv_safe(entry.event_kind),
                    "target_kind": csv_safe(entry.target_kind or ""),
                    "target_id": csv_safe(entry.target_id or ""),
                    "payload": csv_safe(str(entry.payload) if entry.payload else ""),
                    "actor_ip": csv_safe(entry.actor_ip or ""),
                    "created_at": entry.created_at.isoformat(),
                }
            )

        cursor = result.next_cursor
        if cursor is None:
            break

    csv_bytes = buf.getvalue().encode("utf-8")
    today = datetime.datetime.now(datetime.UTC).date().isoformat()
    filename = f"audit-log-{today}.csv"

    return StreamingResponse(
        iter([csv_bytes]),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(len(csv_bytes)),
        },
    )
