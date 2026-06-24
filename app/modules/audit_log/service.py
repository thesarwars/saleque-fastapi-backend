from __future__ import annotations

import datetime
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit_log.repository import AuditLogRepository
from app.modules.audit_log.schemas import AuditLogEntry, AuditLogListOut


class AuditLogService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = AuditLogRepository(session)

    async def record(
        self,
        *,
        action: str,
        organization_id: uuid.UUID | None = None,
        user_id: uuid.UUID | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        metadata: dict | None = None,
        ip_address: str | None = None,
    ) -> None:
        await self._repo.create(
            action=action,
            organization_id=organization_id,
            user_id=user_id,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata=metadata,
            ip_address=ip_address,
        )

    async def list_events(
        self,
        *,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
        event_kind: str | None = None,
        date_from: datetime.datetime | None = None,
        date_to: datetime.datetime | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> AuditLogListOut:
        """Return a cursor-paginated, org-scoped page of audit log entries.

        RLS policy ``audit_log_isolation`` on the DB enforces org isolation via
        ``organization_id = current_setting('app.organization_id')``.  The query
        additionally filters explicitly on ``organization_id`` to utilise the
        composite indexes added in migration 022.

        Org-scoping: RLS is active on audit_log (audit_log_isolation policy).
        The query also explicitly filters by organization_id to hit indexes
        ix_audit_log_org_created / ix_audit_log_org_action_created.
        """
        rows, next_cursor = await self._repo.list(
            organization_id=organization_id,
            actor_user_id=actor_user_id,
            event_kind=event_kind,
            date_from=date_from,
            date_to=date_to,
            cursor=cursor,
            limit=limit,
        )
        total = await self._repo.count(
            organization_id=organization_id,
            actor_user_id=actor_user_id,
            event_kind=event_kind,
            date_from=date_from,
            date_to=date_to,
        )
        items = [AuditLogEntry.from_orm_row(row) for row in rows]
        return AuditLogListOut(items=items, next_cursor=next_cursor, total=total)
