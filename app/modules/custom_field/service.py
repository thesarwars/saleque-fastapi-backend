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

_SELECT_TYPES = {"single_select", "multi_select"}


def _validate_value_against_options(field, value) -> None:
    """Reject a select/multi_select value that isn't one of the field's choices.

    A null value clears the field and is always allowed; option validation only
    applies to select-typed fields (EPIC-09 quality AC).
    """
    if field.field_type not in _SELECT_TYPES or value is None:
        return
    choices = set((field.options or {}).get("choices") or [])
    supplied = value if isinstance(value, list) else [value]
    invalid = [v for v in supplied if v not in choices]
    if invalid:
        raise AppError(
            "E_VALIDATION",
            f"invalid option(s) for field '{field.name}': {invalid}",
            status_code=422,
        )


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
        # confirm_option_removal is a control flag, not a model column.
        confirm = updates.pop("confirm_option_removal", False)

        # A field cannot change type once values exist (EPIC-09 risk control).
        new_type = updates.get("field_type")
        if new_type is not None and new_type != field.field_type:
            if await self._repo.has_values(field_id):
                raise AppError(
                    "E_CONFLICT",
                    "Cannot change the type of a field that already has values",
                    status_code=409,
                )
        effective_type = new_type or field.field_type

        # Removing an existing select option requires confirmation; on confirm
        # the affected stored values are reassigned to NULL in this transaction.
        removed: set[str] = set()
        if "options" in updates and updates["options"] is not None:
            new_choices = list(updates["options"])
            old_choices = set((field.options or {}).get("choices") or [])
            removed = old_choices - set(new_choices)
            if removed and not confirm:
                raise AppError(
                    "E_CONFLICT",
                    f"Removing option(s) {sorted(removed)} requires confirmation",
                    status_code=409,
                )
            updates["options"] = {"choices": new_choices}

        updated = await self._repo.update(field, **updates)

        if removed:
            await self._repo.null_values_for_removed_options(
                field_id=field_id,
                workspace_id=workspace_id,
                removed=removed,
                is_multi=(effective_type == "multi_select"),
            )
        return updated

    async def validate_required_for_create(
        self,
        *,
        workspace_id: uuid.UUID,
        record_kind: str,
        supplied: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Ensure every required custom field for this record kind is supplied.

        Called inside a record module's create transaction (lead/account/deal/
        task) BEFORE the record is persisted, so a missing required field aborts
        the whole create atomically. Returns the supplied map for the caller to
        persist via ``set_value``. Raises 422 naming the first missing field.
        """
        supplied = supplied or {}
        required = await self._repo.list_required(
            workspace_id=workspace_id, applies_to=record_kind
        )
        for field in required:
            val = supplied.get(str(field.id))
            if val is None or val == "" or val == []:
                raise AppError(
                    "E_VALIDATION",
                    f"custom field '{field.name}' is required",
                    status_code=422,
                )
        return supplied

    async def apply_for_create(
        self,
        *,
        workspace_id: uuid.UUID,
        record_kind: str,
        record_id: uuid.UUID,
        supplied: dict[str, Any] | None,
    ) -> None:
        """Validate required custom fields and persist supplied values.

        Runs inside the record's create transaction; a missing required field
        raises 422 and rolls the whole create back. Each supplied value is
        option-validated by ``set_value``.
        """
        supplied = await self.validate_required_for_create(
            workspace_id=workspace_id, record_kind=record_kind, supplied=supplied
        )
        for fid, val in supplied.items():
            await self.set_value(
                workspace_id=workspace_id,
                field_id=uuid.UUID(fid) if isinstance(fid, str) else fid,
                record_kind=record_kind,
                record_id=record_id,
                value=val,
            )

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
        _validate_value_against_options(field, value)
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
