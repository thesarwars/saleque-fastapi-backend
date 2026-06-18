"""Unit tests for CustomFieldService (EPIC-09 / STORY-040).

Repo + session mocked. Focus:
- select/multi_select fields require options on create
- set_value rejects values not in a select field's options
- non-select values and null (clear) are accepted
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.core.exceptions import AppError
from app.modules.custom_field.schemas import CustomFieldCreateIn, CustomFieldUpdateIn
from app.modules.custom_field.service import CustomFieldService

_WS = uuid.uuid7()


def _service() -> CustomFieldService:
    svc = CustomFieldService(AsyncMock())
    svc._repo = AsyncMock()
    return svc


def _field(field_type: str, choices: list[str] | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid7(),
        name="Priority",
        field_type=field_type,
        options={"choices": choices} if choices is not None else None,
    )


# --- create-time option requirement ---------------------------------------


async def test_create_select_without_options_rejected() -> None:
    svc = _service()
    payload = CustomFieldCreateIn(
        name="Priority", field_type="single_select", applies_to=["lead"], options=None
    )
    with pytest.raises(AppError) as exc:
        await svc.create_field(payload, workspace_id=_WS)
    assert exc.value.status_code == 422
    svc._repo.create.assert_not_called()


async def test_create_select_with_options_ok() -> None:
    svc = _service()
    payload = CustomFieldCreateIn(
        name="Priority",
        field_type="single_select",
        applies_to=["lead"],
        options=["Low", "High"],
    )
    await svc.create_field(payload, workspace_id=_WS)
    svc._repo.create.assert_awaited_once()


# --- value-write option validation -----------------------------------------


async def test_set_value_invalid_select_rejected() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("single_select", ["Low", "High"])
    with pytest.raises(AppError) as exc:
        await svc.set_value(
            workspace_id=_WS,
            field_id=uuid.uuid7(),
            record_kind="lead",
            record_id=uuid.uuid7(),
            value="Urgent",
        )
    assert exc.value.status_code == 422
    svc._repo.set_value.assert_not_called()


async def test_set_value_valid_select_ok() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("single_select", ["Low", "High"])
    await svc.set_value(
        workspace_id=_WS,
        field_id=uuid.uuid7(),
        record_kind="lead",
        record_id=uuid.uuid7(),
        value="High",
    )
    svc._repo.set_value.assert_awaited_once()


async def test_set_value_multi_select_partial_invalid_rejected() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("multi_select", ["A", "B", "C"])
    with pytest.raises(AppError):
        await svc.set_value(
            workspace_id=_WS,
            field_id=uuid.uuid7(),
            record_kind="deal",
            record_id=uuid.uuid7(),
            value=["A", "Z"],
        )


async def test_set_value_text_field_not_option_checked() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("text", None)
    await svc.set_value(
        workspace_id=_WS,
        field_id=uuid.uuid7(),
        record_kind="lead",
        record_id=uuid.uuid7(),
        value="anything goes",
    )
    svc._repo.set_value.assert_awaited_once()


async def test_set_value_null_clears_without_validation() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("single_select", ["Low", "High"])
    await svc.set_value(
        workspace_id=_WS,
        field_id=uuid.uuid7(),
        record_kind="lead",
        record_id=uuid.uuid7(),
        value=None,
    )
    svc._repo.set_value.assert_awaited_once()


# --- type-change lock ------------------------------------------------------


async def test_change_type_with_values_blocked() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("single_select", ["Low", "High"])
    svc._repo.has_values.return_value = True
    with pytest.raises(AppError) as exc:
        await svc.update_field(
            uuid.uuid7(), CustomFieldUpdateIn(field_type="text"), workspace_id=_WS
        )
    assert exc.value.status_code == 409
    svc._repo.update.assert_not_called()


async def test_change_type_without_values_ok() -> None:
    svc = _service()
    field = _field("single_select", ["Low", "High"])
    svc._repo.get.return_value = field
    svc._repo.has_values.return_value = False
    svc._repo.update.return_value = field
    await svc.update_field(
        uuid.uuid7(), CustomFieldUpdateIn(field_type="text"), workspace_id=_WS
    )
    svc._repo.update.assert_awaited_once()


# --- remove-option confirmation flow ---------------------------------------


async def test_remove_option_without_confirm_blocked() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("single_select", ["A", "B", "C"])
    with pytest.raises(AppError) as exc:
        await svc.update_field(
            uuid.uuid7(),
            CustomFieldUpdateIn(options=["A", "B"]),
            workspace_id=_WS,
        )
    assert exc.value.status_code == 409
    svc._repo.update.assert_not_called()
    svc._repo.null_values_for_removed_options.assert_not_called()


async def test_remove_option_with_confirm_nulls_values() -> None:
    svc = _service()
    field = _field("single_select", ["A", "B", "C"])
    svc._repo.get.return_value = field
    svc._repo.update.return_value = field
    await svc.update_field(
        uuid.uuid7(),
        CustomFieldUpdateIn(options=["A", "B"], confirm_option_removal=True),
        workspace_id=_WS,
    )
    svc._repo.update.assert_awaited_once()
    svc._repo.null_values_for_removed_options.assert_awaited_once()
    kwargs = svc._repo.null_values_for_removed_options.await_args.kwargs
    assert kwargs["removed"] == {"C"}
    assert kwargs["is_multi"] is False


async def test_add_option_does_not_require_confirm() -> None:
    svc = _service()
    field = _field("multi_select", ["A", "B"])
    svc._repo.get.return_value = field
    svc._repo.update.return_value = field
    await svc.update_field(
        uuid.uuid7(),
        CustomFieldUpdateIn(options=["A", "B", "C"]),
        workspace_id=_WS,
    )
    svc._repo.update.assert_awaited_once()
    svc._repo.null_values_for_removed_options.assert_not_called()


# --- required-on-create validation -----------------------------------------


def _required_field(name: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid7(), name=name, is_required=True)


async def test_required_missing_rejected() -> None:
    svc = _service()
    field = _required_field("Region")
    svc._repo.list_required.return_value = [field]
    with pytest.raises(AppError) as exc:
        await svc.validate_required_for_create(
            workspace_id=_WS, record_kind="lead", supplied={}
        )
    assert exc.value.status_code == 422
    assert "Region" in exc.value.message


async def test_required_present_ok() -> None:
    svc = _service()
    field = _required_field("Region")
    svc._repo.list_required.return_value = [field]
    out = await svc.validate_required_for_create(
        workspace_id=_WS, record_kind="lead", supplied={str(field.id): "EMEA"}
    )
    assert out == {str(field.id): "EMEA"}
