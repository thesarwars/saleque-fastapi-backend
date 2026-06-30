"""Web Push subscription repository (EPIC-26 / STORY-069)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.realtime.models import WebPushSubscription


class WebPushSubscriptionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    async def add(
        self,
        user_id: uuid.UUID,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_agent: str | None,
    ) -> WebPushSubscription:
        """Insert a new subscription row and return it."""
        sub = WebPushSubscription(
            id=uuid.uuid7(),
            user_id=user_id,
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth,
            user_agent=user_agent,
        )
        self._session.add(sub)
        await self._session.flush()
        await self._session.refresh(sub)
        return sub

    async def upsert_subscription(
        self,
        user_id: uuid.UUID,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_agent: str | None,
    ) -> WebPushSubscription:
        """Insert or update a subscription row keyed on endpoint.

        On conflict on the ``uq_web_push_subscriptions_endpoint`` constraint
        the row is updated in place: user_id, p256dh, auth, user_agent and
        last_used_at are all overwritten.  This makes re-subscribing
        idempotent and handles the endpoint-reassign case (browser moves
        from one user account to another).

        The cross-user reassign path requires RLS bypass in the calling
        layer — this method does not add bypass logic itself.
        """
        now = datetime.now(UTC)
        stmt = (
            pg_insert(WebPushSubscription)
            .values(
                id=uuid.uuid7(),
                user_id=user_id,
                endpoint=endpoint,
                p256dh=p256dh,
                auth=auth,
                user_agent=user_agent,
            )
            .on_conflict_do_update(
                constraint="uq_web_push_subscriptions_endpoint",
                set_={
                    "user_id": user_id,
                    "p256dh": p256dh,
                    "auth": auth,
                    "user_agent": user_agent,
                    "last_used_at": now,
                },
            )
            .returning(WebPushSubscription)
        )
        result = await self._session.execute(
            stmt, execution_options={"populate_existing": True}
        )
        return result.scalar_one()

    async def touch_last_used(
        self,
        *,
        endpoint: str | None = None,
        sub_id: uuid.UUID | None = None,
    ) -> None:
        """Set last_used_at = now() for the row matching endpoint or sub_id.

        At least one keyword argument must be provided.  When both are given,
        endpoint takes precedence.
        """
        now = datetime.now(UTC)
        if endpoint is not None:
            stmt = (
                update(WebPushSubscription)
                .where(WebPushSubscription.endpoint == endpoint)
                .values(last_used_at=now)
                .execution_options(synchronize_session=False)
            )
        elif sub_id is not None:
            stmt = (
                update(WebPushSubscription)
                .where(WebPushSubscription.id == sub_id)
                .values(last_used_at=now)
                .execution_options(synchronize_session=False)
            )
        else:
            raise ValueError("touch_last_used requires endpoint or sub_id")
        await self._session.execute(stmt)
        # Expire all identity-map objects so callers see fresh DB values on
        # next access (the bulk UPDATE with synchronize_session=False does not
        # update in-memory ORM instances).
        self._session.expire_all()

    async def delete_by_id(self, sub_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        """Delete the row identified by (sub_id, user_id).

        Returns True if a row was deleted, False if not found.
        """
        stmt = delete(WebPushSubscription).where(
            WebPushSubscription.id == sub_id,
            WebPushSubscription.user_id == user_id,
        )
        result = await self._session.execute(stmt)
        return result.rowcount > 0

    async def delete_by_endpoint(self, endpoint: str) -> int:
        """Delete the row with the given endpoint.

        Returns the number of rows deleted (0 or 1).
        Used by the push-send path after receiving a 410 Gone from the push service.
        """
        stmt = delete(WebPushSubscription).where(
            WebPushSubscription.endpoint == endpoint
        )
        result = await self._session.execute(stmt)
        return result.rowcount

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    async def list_for_user(self, user_id: uuid.UUID) -> list[WebPushSubscription]:
        """Return all subscriptions for *user_id*, ordered by created_at desc."""
        result = await self._session.execute(
            select(WebPushSubscription)
            .where(WebPushSubscription.user_id == user_id)
            .order_by(WebPushSubscription.created_at.desc())
        )
        return list(result.scalars().all())

    async def get_by_endpoint(self, endpoint: str) -> WebPushSubscription | None:
        """Return the subscription row for the given endpoint, or None."""
        result = await self._session.execute(
            select(WebPushSubscription).where(
                WebPushSubscription.endpoint == endpoint
            )
        )
        return result.scalar_one_or_none()

    async def count_for_user(self, user_id: uuid.UUID) -> int:
        """Return the number of active subscriptions for *user_id*."""
        result = await self._session.execute(
            select(func.count())
            .select_from(WebPushSubscription)
            .where(WebPushSubscription.user_id == user_id)
        )
        return result.scalar_one()
