from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.modules.custom_field.models import CustomField, CustomFieldValue


class CustomFieldRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _base_stmt(self, workspace_id: uuid.UUID, applies_to: str | None, search: str | None):
        stmt = select(CustomField).where(
            CustomField.workspace_id == workspace_id,
            CustomField.deleted_at.is_(None),
        )
        if applies_to:
            stmt = stmt.where(CustomField.applies_to.contains([applies_to]))
        if search:
            stmt = stmt.where(CustomField.name.ilike(f"%{search}%"))
        return stmt

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        applies_to: str | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[CustomField]:
        stmt = self._base_stmt(workspace_id, applies_to, search)
        stmt = stmt.order_by(CustomField.position, CustomField.name).limit(limit).offset(offset)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def count(
        self,
        *,
        workspace_id: uuid.UUID,
        applies_to: str | None = None,
        search: str | None = None,
    ) -> int:
        base = self._base_stmt(workspace_id, applies_to, search)
        stmt = select(func.count()).select_from(base.subquery())
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def get(
        self, field_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> CustomField | None:
        result = await self._session.execute(
            select(CustomField).where(
                CustomField.id == field_id,
                CustomField.workspace_id == workspace_id,
                CustomField.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def create(self, *, workspace_id: uuid.UUID, **fields) -> CustomField:
        cf = CustomField(workspace_id=workspace_id, **fields)
        self._session.add(cf)
        await self._session.flush()
        return cf

    async def update(self, field: CustomField, **fields) -> CustomField:
        for k, v in fields.items():
            setattr(field, k, v)
        await self._session.flush()
        return field

    async def soft_delete(self, field: CustomField) -> None:
        import datetime
        field.deleted_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()

    async def list_required(
        self, *, workspace_id: uuid.UUID, applies_to: str
    ) -> list[CustomField]:
        result = await self._session.execute(
            select(CustomField).where(
                CustomField.workspace_id == workspace_id,
                CustomField.deleted_at.is_(None),
                CustomField.is_required.is_(True),
                CustomField.applies_to.contains([applies_to]),
            )
        )
        return list(result.scalars().all())

    async def null_values_for_removed_options(
        self,
        *,
        field_id: uuid.UUID,
        workspace_id: uuid.UUID,
        removed: set[str],
        is_multi: bool,
    ) -> int:
        """Reassign stored values that reference a removed select option.

        Workspace-scoped (RLS defense-in-depth). single_select values that equal
        a removed option are nulled; multi_select values have the removed
        option(s) pruned from the array (becoming NULL when the array empties).
        Returns the number of affected value rows.
        """
        if not removed:
            return 0
        result = await self._session.execute(
            select(CustomFieldValue).where(
                CustomFieldValue.custom_field_id == field_id,
                CustomFieldValue.workspace_id == workspace_id,
            )
        )
        rows = list(result.scalars().all())
        affected = 0
        for cfv in rows:
            if is_multi:
                current = cfv.value if isinstance(cfv.value, list) else []
                pruned = [v for v in current if v not in removed]
                if len(pruned) != len(current):
                    cfv.value = pruned or None
                    affected += 1
            elif cfv.value in removed:
                cfv.value = None
                affected += 1
        if affected:
            await self._session.flush()
        return affected

    async def has_values(self, field_id: uuid.UUID) -> bool:
        result = await self._session.execute(
            select(CustomFieldValue.id).where(
                CustomFieldValue.custom_field_id == field_id
            ).limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def set_value(
        self,
        *,
        workspace_id: uuid.UUID,
        custom_field_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
        value,
    ) -> CustomFieldValue:
        existing = await self._session.execute(
            select(CustomFieldValue).where(
                CustomFieldValue.custom_field_id == custom_field_id,
                CustomFieldValue.record_kind == record_kind,
                CustomFieldValue.record_id == record_id,
            )
        )
        cfv = existing.scalar_one_or_none()
        if cfv is None:
            cfv = CustomFieldValue(
                workspace_id=workspace_id,
                custom_field_id=custom_field_id,
                record_kind=record_kind,
                record_id=record_id,
                value=value,
            )
            self._session.add(cfv)
        else:
            cfv.value = value
        await self._session.flush()
        return cfv

    async def get_values_for_record(
        self,
        *,
        workspace_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
    ) -> list[tuple[CustomField, CustomFieldValue]]:
        result = await self._session.execute(
            select(CustomFieldValue)
            .options(joinedload(CustomFieldValue.field))
            .where(
                CustomFieldValue.workspace_id == workspace_id,
                CustomFieldValue.record_kind == record_kind,
                CustomFieldValue.record_id == record_id,
            )
        )
        rows = list(result.scalars().all())
        return [(r.field, r) for r in rows]
