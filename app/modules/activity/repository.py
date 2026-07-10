from __future__ import annotations

import base64
import datetime
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.activity.models import Activity


def _encode_cursor(occurred_at: datetime.datetime, activity_id: uuid.UUID) -> str:
    raw = f"{occurred_at.isoformat()}|{activity_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime.datetime, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    ts_str, id_str = raw.split("|", 1)
    return datetime.datetime.fromisoformat(ts_str), uuid.UUID(id_str)


class ActivityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[Activity], str | None]:
        stmt = select(Activity).where(
            Activity.workspace_id == workspace_id,
            Activity.parent_kind == parent_kind,
            Activity.parent_id == parent_id,
            Activity.deleted_at.is_(None),
        )
        if cursor:
            pivot_ts, pivot_id = _decode_cursor(cursor)
            stmt = stmt.where(
                or_(
                    Activity.occurred_at < pivot_ts,
                    (Activity.occurred_at == pivot_ts) & (Activity.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Activity.occurred_at.desc(), Activity.id.desc()).limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())

        next_cursor: str | None = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.occurred_at, last.id)

        return rows, next_cursor

    async def list_unmatched(
        self,
        *,
        workspace_id: uuid.UUID,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[Activity], str | None]:
        """List unmatched inbound activities (parent_kind='unmatched', no parent).

        Powers the workspace-wide "/inbox" triage queue (STORY-038). Same
        keyset pagination contract as list(), ordered by occurred_at DESC.
        """
        stmt = select(Activity).where(
            Activity.workspace_id == workspace_id,
            Activity.parent_kind == "unmatched",
            Activity.parent_id.is_(None),
            Activity.deleted_at.is_(None),
        )
        if cursor:
            pivot_ts, pivot_id = _decode_cursor(cursor)
            stmt = stmt.where(
                or_(
                    Activity.occurred_at < pivot_ts,
                    (Activity.occurred_at == pivot_ts) & (Activity.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Activity.occurred_at.desc(), Activity.id.desc()).limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())

        next_cursor: str | None = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.occurred_at, last.id)

        return rows, next_cursor

    async def count_unmatched(self, *, workspace_id: uuid.UUID) -> int:
        result = await self._session.execute(
            select(func.count()).select_from(Activity).where(
                Activity.workspace_id == workspace_id,
                Activity.parent_kind == "unmatched",
                Activity.parent_id.is_(None),
                Activity.deleted_at.is_(None),
            )
        )
        return result.scalar_one()

    async def count(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
    ) -> int:
        result = await self._session.execute(
            select(func.count()).select_from(Activity).where(
                Activity.workspace_id == workspace_id,
                Activity.parent_kind == parent_kind,
                Activity.parent_id == parent_id,
                Activity.deleted_at.is_(None),
            )
        )
        return result.scalar_one()

    async def count_inbound_emails(self, *, workspace_id: uuid.UUID) -> int:
        """Count non-deleted inbound email activities for the workspace.

        Used by GetStartedService (EPIC-16, STORY-060) to determine whether the
        connect-inbox milestone is complete: a workspace that has received at
        least one inbound email has demonstrably connected its forwarding inbox.
        Inbound emails are created with kind='email', direction='inbound'
        (matched to a record or filed under the 'unmatched' inbox queue).
        """
        result = await self._session.execute(
            select(func.count()).select_from(Activity).where(
                Activity.workspace_id == workspace_id,
                Activity.kind == "email",
                Activity.direction == "inbound",
                Activity.deleted_at.is_(None),
            )
        )
        return result.scalar_one()

    async def get(
        self, activity_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Activity | None:
        result = await self._session.execute(
            select(Activity).where(
                Activity.id == activity_id,
                Activity.workspace_id == workspace_id,
                Activity.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def recent(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 10,
    ) -> list[Activity]:
        """Return the most-recent non-deleted activities for the workspace.

        Ordered newest-first (occurred_at DESC, id DESC). RLS is enforced by
        the session's app.workspace_id setting applied upstream.
        """
        result = await self._session.execute(
            select(Activity)
            .where(
                Activity.workspace_id == workspace_id,
                Activity.deleted_at.is_(None),
            )
            .order_by(Activity.occurred_at.desc(), Activity.id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def create(self, **fields) -> Activity:
        activity = Activity(**fields)
        self._session.add(activity)
        await self._session.flush()
        return activity

    async def update_body(self, activity: Activity, body: str) -> Activity:
        activity.body = body
        await self._session.flush()
        return activity

    async def soft_delete(self, activity: Activity) -> None:
        activity.deleted_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()

    # ------------------------------------------------------------------
    # Trash lifecycle (EPIC-16 / STORY-061)
    # ------------------------------------------------------------------

    async def list_soft_deleted(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Activity], int]:
        """Return (rows, total) for soft-deleted activities in this workspace."""
        base = select(Activity).where(
            Activity.workspace_id == workspace_id,
            Activity.deleted_at.is_not(None),
            Activity.purged_at.is_(None),
        )
        count_stmt = select(func.count()).select_from(Activity).where(
            Activity.workspace_id == workspace_id,
            Activity.deleted_at.is_not(None),
            Activity.purged_at.is_(None),
        )
        total_result = await self._session.execute(count_stmt)
        total = total_result.scalar_one()

        stmt = (
            base
            .order_by(Activity.deleted_at.desc(), Activity.id.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        return rows, total

    async def list_soft_deleted_for_parent(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
    ) -> list[Activity]:
        """Return all soft-deleted activities for a given parent (used by cascade restore/purge)."""
        result = await self._session.execute(
            select(Activity).where(
                Activity.workspace_id == workspace_id,
                Activity.parent_kind == parent_kind,
                Activity.parent_id == parent_id,
                Activity.deleted_at.is_not(None),
            )
        )
        return list(result.scalars().all())

    async def restore_row(self, activity: Activity) -> Activity:
        """Clear deleted_at to un-delete this activity."""
        activity.deleted_at = None
        await self._session.flush()
        return activity

    async def hard_delete_row(self, activity: Activity) -> None:
        """Permanently DELETE the activity row from the database."""
        await self._session.delete(activity)
        await self._session.flush()

    async def get_soft_deleted(
        self, activity_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Activity | None:
        """Fetch a soft-deleted, not-yet-purged activity by id."""
        result = await self._session.execute(
            select(Activity).where(
                Activity.id == activity_id,
                Activity.workspace_id == workspace_id,
                Activity.deleted_at.is_not(None),
                Activity.purged_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def purge_row(self, activity: Activity) -> None:
        """Set purged_at to mark this activity as purged (not visible in trash). Never hard-deletes."""
        activity.purged_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()
