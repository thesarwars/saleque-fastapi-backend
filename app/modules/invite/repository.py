from __future__ import annotations

import datetime
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.invite.models import Invite


class InviteRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID | None,
        email: str,
        role_id: uuid.UUID,
        token_hash: str,
        invited_by: uuid.UUID,
        expires_at: datetime.datetime,
    ) -> Invite:
        invite = Invite(
            organization_id=organization_id,
            workspace_id=workspace_id,
            email=email,
            role_id=role_id,
            token_hash=token_hash,
            invited_by=invited_by,
            status="pending",
            expires_at=expires_at,
        )
        self._session.add(invite)
        await self._session.flush()
        return invite

    async def get_by_id(self, invite_id: uuid.UUID) -> Invite | None:
        result = await self._session.execute(
            select(Invite).where(Invite.id == invite_id)
        )
        return result.scalar_one_or_none()

    async def get_by_token_hash(self, token_hash: str) -> Invite | None:
        result = await self._session.execute(
            select(Invite).where(Invite.token_hash == token_hash)
        )
        return result.scalar_one_or_none()

    async def get_pending_by_email_and_org(
        self, email: str, organization_id: uuid.UUID
    ) -> Invite | None:
        result = await self._session.execute(
            select(Invite).where(
                Invite.email == email,
                Invite.organization_id == organization_id,
                Invite.status == "pending",
            )
        )
        return result.scalar_one_or_none()

    async def list_pending_for_org(self, organization_id: uuid.UUID) -> list[Invite]:
        result = await self._session.execute(
            select(Invite).where(
                Invite.organization_id == organization_id,
                Invite.status == "pending",
            )
        )
        return list(result.scalars().all())

    async def update_token(
        self,
        invite: Invite,
        *,
        token_hash: str,
        expires_at: datetime.datetime,
    ) -> Invite:
        invite.token_hash = token_hash
        invite.expires_at = expires_at
        await self._session.flush()
        return invite

    async def set_status(
        self,
        invite: Invite,
        status: str,
        *,
        accepted_at: datetime.datetime | None = None,
    ) -> Invite:
        invite.status = status
        if accepted_at is not None:
            invite.accepted_at = accepted_at
        await self._session.flush()
        return invite
