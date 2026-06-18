from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.tag.models import Tag
from app.modules.tag.repository import TagRepository
from app.modules.tag.schemas import TagListOut, TagOut


class TagService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = TagRepository(session)

    async def list_tags(
        self, *, workspace_id: uuid.UUID, limit: int = 10, offset: int = 0
    ) -> TagListOut:
        items = await self._repo.list(workspace_id=workspace_id, limit=limit, offset=offset)
        total = await self._repo.count(workspace_id=workspace_id)
        return TagListOut(
            items=[TagOut.model_validate(t) for t in items],
            total=total,
            has_more=(offset + len(items)) < total,
        )

    async def create_tag(
        self, *, workspace_id: uuid.UUID, name: str, color: str | None = None
    ) -> Tag:
        existing = await self._repo.get_by_name(name, workspace_id=workspace_id)
        if existing is not None:
            raise AppError("E_TAG_EXISTS", f"Tag '{name}' already exists", status_code=409)
        return await self._repo.create(workspace_id=workspace_id, name=name, color=color)

    async def delete_tag(self, tag_id: uuid.UUID, *, workspace_id: uuid.UUID) -> None:
        tag = await self._repo.get(tag_id, workspace_id=workspace_id)
        if tag is None:
            raise AppError("E_NOT_FOUND", "Tag not found", status_code=404)
        await self._repo.soft_delete(tag)

    async def tag_record(
        self,
        *,
        workspace_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
        tag_id: uuid.UUID | None = None,
        name: str | None = None,
        color: str | None = None,
        allow_create: bool = True,
    ) -> Tag:
        if tag_id is None and name is None:
            raise AppError("E_VALIDATION", "tag_id or name is required", status_code=422)
        if tag_id is not None:
            tag = await self._repo.get(tag_id, workspace_id=workspace_id)
            if tag is None:
                raise AppError("E_NOT_FOUND", "Tag not found", status_code=404)
        else:
            assert name is not None
            tag = await self._repo.get_by_name(name, workspace_id=workspace_id)
            if tag is None:
                # Inline-create requires create:tag:workspace even though
                # attaching an existing tag only needs the lighter perm.
                if not allow_create:
                    raise AppError(
                        "E_PERM_DENIED",
                        "You don't have permission to create tags",
                        status_code=403,
                    )
                tag = await self._repo.create(workspace_id=workspace_id, name=name, color=color)
        await self._repo.add_to_record(
            workspace_id=workspace_id,
            tag_id=tag.id,
            record_kind=record_kind,
            record_id=record_id,
        )
        return tag

    async def untag_record(
        self,
        *,
        workspace_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
        tag_id: uuid.UUID,
    ) -> None:
        await self._repo.remove_from_record(
            tag_id=tag_id, record_kind=record_kind, record_id=record_id
        )

    async def get_record_tags(
        self,
        *,
        workspace_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
    ) -> list[Tag]:
        return await self._repo.get_for_record(
            workspace_id=workspace_id,
            record_kind=record_kind,
            record_id=record_id,
        )
