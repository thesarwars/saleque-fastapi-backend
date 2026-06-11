from __future__ import annotations

import datetime
import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.tag.models import RecordTag, Tag


class TagRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list(
        self, *, workspace_id: uuid.UUID, limit: int = 10, offset: int = 0
    ) -> list[Tag]:
        result = await self._session.execute(
            select(Tag)
            .where(Tag.workspace_id == workspace_id, Tag.deleted_at.is_(None))
            .order_by(Tag.name)
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())

    async def count(self, *, workspace_id: uuid.UUID) -> int:
        from sqlalchemy import func
        result = await self._session.execute(
            select(func.count()).select_from(Tag).where(
                Tag.workspace_id == workspace_id, Tag.deleted_at.is_(None)
            )
        )
        return result.scalar_one()

    async def get(self, tag_id: uuid.UUID, *, workspace_id: uuid.UUID) -> Tag | None:
        result = await self._session.execute(
            select(Tag).where(
                Tag.id == tag_id,
                Tag.workspace_id == workspace_id,
                Tag.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def get_by_name(self, name: str, *, workspace_id: uuid.UUID) -> Tag | None:
        result = await self._session.execute(
            select(Tag).where(
                Tag.workspace_id == workspace_id,
                Tag.name == name,
                Tag.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def create(
        self, *, workspace_id: uuid.UUID, name: str, color: str | None = None
    ) -> Tag:
        tag = Tag(workspace_id=workspace_id, name=name, color=color)
        self._session.add(tag)
        await self._session.flush()
        return tag

    async def soft_delete(self, tag: Tag) -> None:
        tag.deleted_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.execute(
            delete(RecordTag).where(RecordTag.tag_id == tag.id)
        )
        await self._session.flush()

    async def add_to_record(
        self,
        *,
        workspace_id: uuid.UUID,
        tag_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
    ) -> RecordTag:
        existing = await self._session.execute(
            select(RecordTag).where(
                RecordTag.tag_id == tag_id,
                RecordTag.record_kind == record_kind,
                RecordTag.record_id == record_id,
            )
        )
        rt = existing.scalar_one_or_none()
        if rt is not None:
            return rt
        rt = RecordTag(
            workspace_id=workspace_id,
            tag_id=tag_id,
            record_kind=record_kind,
            record_id=record_id,
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
        self._session.add(rt)
        await self._session.flush()
        return rt

    async def remove_from_record(
        self,
        *,
        tag_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
    ) -> None:
        await self._session.execute(
            delete(RecordTag).where(
                RecordTag.tag_id == tag_id,
                RecordTag.record_kind == record_kind,
                RecordTag.record_id == record_id,
            )
        )
        await self._session.flush()

    async def get_for_record(
        self,
        *,
        workspace_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
    ) -> list[Tag]:
        result = await self._session.execute(
            select(Tag)
            .join(RecordTag, RecordTag.tag_id == Tag.id)
            .where(
                RecordTag.workspace_id == workspace_id,
                RecordTag.record_kind == record_kind,
                RecordTag.record_id == record_id,
                Tag.deleted_at.is_(None),
            )
            .order_by(Tag.name)
        )
        return list(result.scalars().all())
