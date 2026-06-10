from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.custom_field.models import CustomField, CustomFieldValue
from app.modules.custom_field.repository import CustomFieldRepository
from app.modules.custom_field.schemas import (
    CustomFieldCreateIn,
    CustomFieldListOut,
    CustomFieldOut,
    CustomFieldUpdateIn,
    CustomFieldValueOut,
)

_SELECT_TYPES = {"select", "multi_select"}


class CustomFieldService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = CustomFieldRepository(session)

    async def list_fields(
        self,
        *,
        workspace_id: uuid.UUID,
        applies_to: str | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> CustomFieldListOut:
        items = await self._repo.list(
            workspace_id=workspace_id,
            applies_to=applies_to,
            search=search,
            limit=limit,
            offset=offset,
        )
        total = await self._repo.count(workspace_id=workspace_id, applies_to=applies_to, search=search)
        return CustomFieldListOut(
            items=[CustomFieldOut.model_validate(f) for f in items],
            total=total,
            has_more=(offset + len(items)) < total,
        )

    async def create_field(
        self, payload: CustomFieldCreateIn, *, workspace_id: uuid.UUID
    ) -> CustomField:
        if payload.field_type in _SELECT_TYPES and not payload.options:
            raise AppError(
                "E_VALIDATION",
                f"options are required for field_type '{payload.field_type}'",
                status_code=422,
            )
        options = {"choices": payload.options} if payload.options else None
        return await self._repo.create(
            workspace_id=workspace_id,
            name=payload.name,
            field_type=payload.field_type,
            is_required=payload.is_required,
            applies_to=payload.applies_to,
            options=options,
        )

    async def update_field(
        self,
        field_id: uuid.UUID,
        payload: CustomFieldUpdateIn,
        *,
        workspace_id: uuid.UUID,
    ) -> CustomField:
        field = await self._repo.get(field_id, workspace_id=workspace_id)
        if field is None:
            raise AppError("E_NOT_FOUND", "Custom field not found", status_code=404)
        updates = payload.model_dump(exclude_unset=True)
        if "options" in updates and updates["options"] is not None:
            updates["options"] = {"choices": updates["options"]}
        return await self._repo.update(field, **updates)

    async def delete_field(
        self, field_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> None:
        field = await self._repo.get(field_id, workspace_id=workspace_id)
        if field is None:
            raise AppError("E_NOT_FOUND", "Custom field not found", status_code=404)
        if field.is_required and await self._repo.has_values(field_id):
            raise AppError(
                "E_CONFLICT",
                "Cannot delete a required field that has existing values",
                status_code=409,
            )
        await self._repo.soft_delete(field)

    async def set_value(
        self,
        *,
        workspace_id: uuid.UUID,
        field_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
        value: Any,
    ) -> CustomFieldValue:
        field = await self._repo.get(field_id, workspace_id=workspace_id)
        if field is None:
            raise AppError("E_NOT_FOUND", "Custom field not found", status_code=404)
        return await self._repo.set_value(
            workspace_id=workspace_id,
            custom_field_id=field_id,
            record_kind=record_kind,
            record_id=record_id,
            value=value,
        )

    async def get_record_values(
        self,
        *,
        workspace_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
    ) -> list[CustomFieldValueOut]:
        pairs = await self._repo.get_values_for_record(
            workspace_id=workspace_id,
            record_kind=record_kind,
            record_id=record_id,
        )
        return [
            CustomFieldValueOut(
                field=CustomFieldOut.model_validate(field),
                value=cfv.value,
            )
            for field, cfv in pairs
        ]
