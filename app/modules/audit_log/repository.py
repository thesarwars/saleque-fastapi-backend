from __future__ import annotations

import base64
import datetime
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit_log.models import AuditLog


def _encode_cursor(created_at: datetime.datetime, entry_id: uuid.UUID) -> str:
    raw = f"{created_at.isoformat()}|{entry_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime.datetime, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    ts_str, id_str = raw.split("|", 1)
    return datetime.datetime.fromisoformat(ts_str), uuid.UUID(id_str)


class AuditLogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        action: str,
        organization_id: uuid.UUID | None = None,
        user_id: uuid.UUID | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        metadata: dict | None = None,
        ip_address: str | None = None,
    ) -> AuditLog:
        entry = AuditLog(
            organization_id=organization_id,
            user_id=user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata_json=metadata,
            ip_address=ip_address,
        )
        self._session.add(entry)
        await self._session.flush()
        return entry

    async def list(
        self,
        *,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
        event_kind: str | None = None,
        date_from: datetime.datetime | None = None,
        date_to: datetime.datetime | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[AuditLog], str | None]:
        """Return a cursor-paginated page of audit log rows, newest first.

        Query shaped to hit:
          - ix_audit_log_org_created        (org + created_at DESC)
          - ix_audit_log_org_action_created  (org + action + created_at DESC)
        """
        stmt = select(AuditLog).where(AuditLog.organization_id == organization_id)

        if actor_user_id is not None:
            stmt = stmt.where(AuditLog.user_id == actor_user_id)

        if event_kind is not None:
            stmt = stmt.where(AuditLog.action == event_kind)

        if date_from is not None:
            stmt = stmt.where(AuditLog.created_at >= date_from)

        if date_to is not None:
            stmt = stmt.where(AuditLog.created_at <= date_to)

        if cursor is not None:
            pivot_ts, pivot_id = _decode_cursor(cursor)
            # Keyset: rows with created_at < pivot OR (same ts AND id < pivot)
            stmt = stmt.where(
                or_(
                    AuditLog.created_at < pivot_ts,
                    (AuditLog.created_at == pivot_ts) & (AuditLog.id < pivot_id),
                )
            )

        stmt = stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())

        next_cursor: str | None = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.created_at, last.id)

        return rows, next_cursor

    async def count(
        self,
        *,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
        event_kind: str | None = None,
        date_from: datetime.datetime | None = None,
        date_to: datetime.datetime | None = None,
    ) -> int:
        """Count matching rows (used for total in paged response)."""
        stmt = (
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.organization_id == organization_id)
        )

        if actor_user_id is not None:
            stmt = stmt.where(AuditLog.user_id == actor_user_id)

        if event_kind is not None:
            stmt = stmt.where(AuditLog.action == event_kind)

        if date_from is not None:
            stmt = stmt.where(AuditLog.created_at >= date_from)

        if date_to is not None:
            stmt = stmt.where(AuditLog.created_at <= date_to)

        result = await self._session.execute(stmt)
        return result.scalar_one()
