"""NotificationService — core business logic for EPIC-11."""

from __future__ import annotations

import base64
import datetime
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.modules.audit_log.service import AuditLogService
from app.modules.notification.event_kinds import DEFAULTS, EVENT_KINDS, filter_to_event_kinds
from app.modules.notification.repository import (
    NotificationPreferenceRepository,
    NotificationRepository,
)
from app.modules.notification.schemas import (
    MarkAllReadOut,
    NotificationFeedOut,
    NotificationOut,
    NotificationPageOut,
    PreferenceMatrixOut,
    PreferenceOut,
    PreferenceUpdateIn,
    UnreadCountOut,
)

# ---------------------------------------------------------------------------
# Cursor helpers
# ---------------------------------------------------------------------------

_CURSOR_SEP = "|"


def _encode_cursor(created_at: datetime.datetime, row_id: uuid.UUID) -> str:
    """Encode (created_at, id) as an opaque base64 cursor string.

    Format before encoding: "<iso8601_utc>|<uuid>"
    """
    raw = f"{created_at.isoformat()}{_CURSOR_SEP}{row_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime.datetime, uuid.UUID]:
    """Decode a cursor produced by _encode_cursor.

    Raises ValueError if the cursor is malformed.
    """
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        ts_str, id_str = raw.split(_CURSOR_SEP, 1)
        created_at = datetime.datetime.fromisoformat(ts_str)
        row_id = uuid.UUID(id_str)
    except Exception as exc:
        raise ValueError(f"Invalid cursor: {cursor!r}") from exc
    return created_at, row_id


class NotificationService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = NotificationRepository(session)
        self._pref_repo = NotificationPreferenceRepository(session)

    async def create(
        self,
        *,
        event_kind: str,
        payload: dict,
        recipients: list[uuid.UUID],
        channels: list[str],
        dedup_key: str,
        workspace_id: uuid.UUID,
        deep_link: str | None = None,
    ) -> list[uuid.UUID]:
        """Create one notification row per recipient (dedup by dedup_key:user_id).

        Returns only the ids of newly-inserted rows (duplicates skipped via ON CONFLICT).
        MUST NOT enqueue the Celery task — callers call enqueue_fanout() after commit.
        """
        rows = []
        for user_id in recipients:
            dedup_key_full = f"{dedup_key}:{user_id}"
            rows.append(
                {
                    "workspace_id": workspace_id,
                    "user_id": user_id,
                    "event_kind": event_kind,
                    "payload": payload,
                    "channels": channels,
                    "deep_link": deep_link,
                    "dedup_key": dedup_key_full,
                }
            )
        return await self._repo.bulk_insert_dedup(rows)

    async def unread_count(self, user_id: uuid.UUID) -> UnreadCountOut:
        count = await self._repo.unread_count(user_id)
        return UnreadCountOut(count=count)

    async def recent_feed(
        self, user_id: uuid.UUID, limit: int = 10
    ) -> NotificationFeedOut:
        rows = await self._repo.recent(user_id, limit=limit)
        return NotificationFeedOut(
            items=[NotificationOut.model_validate(r) for r in rows]
        )

    async def mark_read(
        self, notification_id: uuid.UUID, user_id: uuid.UUID
    ) -> NotificationOut:
        row = await self._repo.mark_read(notification_id, user_id)
        if row is None:
            raise AppError("E_NOT_FOUND", "Notification not found", status_code=404)
        return NotificationOut.model_validate(row)

    async def feed(
        self,
        user_id: uuid.UUID,
        *,
        filter_value: str = "all",
        cursor: str | None = None,
        limit: int = 20,
    ) -> NotificationPageOut:
        """Return a cursor-paginated notification feed for the given user.

        filter_value is one of "all" | "assignments" | "mentions" | "system".
        cursor is an opaque string from a previous response's next_cursor.
        """
        event_kinds = filter_to_event_kinds(filter_value)

        cursor_created_at: datetime.datetime | None = None
        cursor_id: uuid.UUID | None = None
        if cursor is not None:
            try:
                cursor_created_at, cursor_id = _decode_cursor(cursor)
            except ValueError as exc:
                raise AppError(
                    "E_INVALID_CURSOR", "Invalid cursor value", status_code=400
                ) from exc

        rows = await self._repo.feed(
            user_id,
            event_kinds=event_kinds,
            cursor_created_at=cursor_created_at,
            cursor_id=cursor_id,
            limit=limit,
        )

        items = [NotificationOut.model_validate(r) for r in rows]
        next_cursor: str | None = None
        if len(rows) == limit:
            last = rows[-1]
            next_cursor = _encode_cursor(last.created_at, last.id)

        return NotificationPageOut(items=items, next_cursor=next_cursor)

    async def mark_all_read(self, user_id: uuid.UUID) -> MarkAllReadOut:
        """Mark all unread notifications for user_id as read.

        Returns the count of rows updated.
        """
        updated = await self._repo.mark_all_read(user_id)
        return MarkAllReadOut(updated=updated)


def _jsonable(fields: dict) -> dict:
    """Make patched fields safe for the audit-log JSONB metadata column."""
    out: dict = {}
    for key, value in fields.items():
        out[key] = value.isoformat() if isinstance(value, datetime.time) else value
    return out


class NotificationPreferenceService:
    """Read/write the per-event channel matrix (STORY-045)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._pref_repo = NotificationPreferenceRepository(session)
        self._audit = AuditLogService(session)

    @staticmethod
    def _to_out(event_kind: str, meta: dict, row) -> PreferenceOut:
        """Build a PreferenceOut from a stored row, or registry defaults if None."""
        if row is None:
            eff = DEFAULTS
        else:
            eff = {
                "in_app": row.in_app,
                "email": row.email,
                "sms": row.sms,
                "push": row.push,
                "quiet_hours_start": row.quiet_hours_start,
                "quiet_hours_end": row.quiet_hours_end,
                "timezone": row.timezone,
            }
        return PreferenceOut(
            event_kind=event_kind,
            label=meta["label"],
            in_app=eff["in_app"],
            email=eff["email"],
            sms=eff["sms"],
            push=eff["push"],
            quiet_hours_start=eff["quiet_hours_start"],
            quiet_hours_end=eff["quiet_hours_end"],
            timezone=eff["timezone"],
            produces_notifications=meta["produces_notifications"],
            push_available=get_settings().push_enabled,
        )

    async def get_matrix(
        self, user_id: uuid.UUID, *, sms_opt_in: bool
    ) -> PreferenceMatrixOut:
        """Return all registry kinds (defaults merged with any stored row).

        Stored kinds not in the registry are appended after, for forward-compat.
        """
        stored = {p.event_kind: p for p in await self._pref_repo.list_for_user(user_id)}
        items = [
            self._to_out(kind, meta, stored.get(kind))
            for kind, meta in EVENT_KINDS.items()
        ]
        for kind, row in stored.items():
            if kind not in EVENT_KINDS:
                items.append(
                    self._to_out(
                        kind,
                        {"label": kind, "produces_notifications": False},
                        row,
                    )
                )
        return PreferenceMatrixOut(items=items, sms_opt_in=sms_opt_in)

    async def update(
        self,
        user_id: uuid.UUID,
        event_kind: str,
        patch: PreferenceUpdateIn,
        *,
        sms_opt_in: bool,
        organization_id: uuid.UUID | None = None,
        ip_address: str | None = None,
    ) -> PreferenceOut:
        if event_kind not in EVENT_KINDS:
            raise AppError(
                "E_NOT_FOUND", f"Unknown event_kind: {event_kind!r}", status_code=404
            )

        fields = patch.model_dump(exclude_unset=True)

        # SMS requires explicit global opt-in (TCPA); push is not available yet.
        if fields.get("sms") is True and not sms_opt_in:
            raise AppError(
                "E_SMS_OPT_IN_REQUIRED",
                "Enable SMS opt-in before turning on SMS notifications.",
                status_code=409,
            )
        if fields.get("push") is True and not get_settings().push_enabled:
            raise AppError(
                "E_PUSH_UNAVAILABLE",
                "Push notifications are not available yet.",
                status_code=422,
            )

        meta = EVENT_KINDS[event_kind]
        if not fields:
            # No-op patch — return the current effective preference unchanged.
            row = await self._pref_repo.get(user_id, event_kind)
            return self._to_out(event_kind, meta, row)

        row = await self._pref_repo.upsert(user_id, event_kind, fields)
        await self._audit.record(
            action="notification.preference_updated",
            organization_id=organization_id,
            user_id=user_id,
            resource_type="notification_preference",
            resource_id=event_kind,
            metadata={"event_kind": event_kind, "changed": _jsonable(fields)},
            ip_address=ip_address,
        )
        return self._to_out(event_kind, meta, row)


def enqueue_fanout(new_ids: list[uuid.UUID]) -> None:
    """Enqueue the fan-out Celery task for newly-inserted notification ids.

    This helper is module-level so it can be called POST-COMMIT by API handlers.
    It imports the Celery task lazily to avoid circular imports at module load time.
    """
    if not new_ids:
        return
    from app.workers.tasks.notifications import fanout  # noqa: PLC0415

    fanout.delay([str(i) for i in new_ids])
