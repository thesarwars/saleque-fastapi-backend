"""Notification repositories."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.notification.models import Notification, NotificationPreference


class NotificationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def bulk_insert_dedup(self, rows: list[dict]) -> list[uuid.UUID]:
        """Insert rows, skipping duplicates on dedup_key.

        Returns the list of ids that were actually inserted (conflicts excluded).
        """
        if not rows:
            return []

        stmt = (
            pg_insert(Notification)
            .values(rows)
            .on_conflict_do_nothing(constraint="uq_notifications_dedup_key")
            .returning(Notification.id)
        )
        result = await self._session.execute(stmt)
        return [row[0] for row in result.fetchall()]

    async def get_by_ids(self, ids: list[uuid.UUID]) -> list[Notification]:
        """Fetch notifications by id list."""
        if not ids:
            return []
        result = await self._session.execute(
            select(Notification).where(Notification.id.in_(ids))
        )
        return list(result.scalars().all())

    async def unread_count(self, user_id: uuid.UUID) -> int:
        """Count rows where read_at IS NULL for the given user."""
        result = await self._session.execute(
            select(func.count()).select_from(Notification).where(
                Notification.user_id == user_id,
                Notification.read_at.is_(None),
            )
        )
        return result.scalar_one()

    async def recent(self, user_id: uuid.UUID, limit: int = 10) -> list[Notification]:
        """Return the most recent notifications for a user, newest first."""
        result = await self._session.execute(
            select(Notification)
            .where(Notification.user_id == user_id)
            .order_by(Notification.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def mark_read(
        self, notification_id: uuid.UUID, user_id: uuid.UUID
    ) -> Notification | None:
        """Set read_at = now() where id + user_id match and not yet read.

        Returns the updated row or None if not found / already read.
        """
        now = datetime.now(UTC)
        stmt = (
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.user_id == user_id,
                Notification.read_at.is_(None),
            )
            .values(read_at=now)
            .returning(Notification)
        )
        result = await self._session.execute(stmt)
        row = result.scalar_one_or_none()
        return row

    async def feed(
        self,
        user_id: uuid.UUID,
        *,
        event_kinds: list[str] | None = None,
        cursor_created_at: datetime | None = None,
        cursor_id: uuid.UUID | None = None,
        limit: int = 20,
    ) -> list[Notification]:
        """Return a cursor-paginated page of notifications, newest-first.

        Keyset pagination on (created_at DESC, id DESC).  Pass cursor_created_at
        + cursor_id (both from the last item of the previous page) to fetch the
        next page.  event_kinds=None means no kind filter (all).
        """
        conditions = [Notification.user_id == user_id]

        if event_kinds is not None:
            if not event_kinds:
                # Empty list means "match nothing" — return early.
                return []
            conditions.append(Notification.event_kind.in_(event_kinds))

        if cursor_created_at is not None and cursor_id is not None:
            # Keyset: rows that come AFTER the cursor when sorted (created_at DESC, id DESC).
            # A row qualifies when:
            #   created_at < cursor_created_at   (strictly older timestamp), OR
            #   created_at == cursor_created_at AND id < cursor_id  (same ts, smaller id)
            conditions.append(
                or_(
                    Notification.created_at < cursor_created_at,
                    and_(
                        Notification.created_at == cursor_created_at,
                        Notification.id < cursor_id,
                    ),
                )
            )

        stmt = (
            select(Notification)
            .where(*conditions)
            .order_by(Notification.created_at.desc(), Notification.id.desc())
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def mark_all_read(self, user_id: uuid.UUID) -> int:
        """Set read_at = now() for all unread notifications of *user_id*.

        Returns the count of rows updated.
        """
        now = datetime.now(UTC)
        stmt = (
            update(Notification)
            .where(
                Notification.user_id == user_id,
                Notification.read_at.is_(None),
            )
            .values(read_at=now)
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        return result.rowcount


class NotificationPreferenceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(
        self, user_id: uuid.UUID, event_kind: str
    ) -> NotificationPreference | None:
        """Return the preference row for this (user, event_kind), or None.

        None means the worker should apply lazy defaults
        (in_app=True, email=True, sms=False, push=False).
        """
        result = await self._session.execute(
            select(NotificationPreference).where(
                NotificationPreference.user_id == user_id,
                NotificationPreference.event_kind == event_kind,
            )
        )
        return result.scalar_one_or_none()

    async def list_for_user(
        self, user_id: uuid.UUID
    ) -> list[NotificationPreference]:
        """Return all preference rows for the user, ordered by event_kind."""
        result = await self._session.execute(
            select(NotificationPreference)
            .where(NotificationPreference.user_id == user_id)
            .order_by(NotificationPreference.event_kind)
        )
        return list(result.scalars().all())

    async def upsert(
        self, user_id: uuid.UUID, event_kind: str, fields: dict
    ) -> NotificationPreference:
        """Insert or update preference row for (user_id, event_kind).

        On conflict on uq_notification_preferences_user_event, only the
        caller-supplied fields and updated_at are overwritten; id/user_id/
        event_kind are left untouched. The insert path uses uuid.uuid7() for id.
        """
        now = datetime.now(UTC)
        set_ = {**fields, "updated_at": now}
        stmt = (
            pg_insert(NotificationPreference)
            .values(
                id=uuid.uuid7(),
                user_id=user_id,
                event_kind=event_kind,
                **fields,
            )
            .on_conflict_do_update(
                constraint="uq_notification_preferences_user_event",
                set_=set_,
            )
            .returning(NotificationPreference)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one()
