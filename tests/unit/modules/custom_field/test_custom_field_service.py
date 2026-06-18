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
from app.modules.custom_field.schemas import CustomFieldCreateIn
from app.modules.custom_field.service import CustomFieldService

_WS = uuid.uuid4()


def _service() -> CustomFieldService:
    svc = CustomFieldService(AsyncMock())
    svc._repo = AsyncMock()
    return svc


def _field(field_type: str, choices: list[str] | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Priority",
        field_type=field_type,
        options={"choices": choices} if choices is not None else None,
    )


# --- create-time option requirement ---------------------------------------


async def test_create_select_without_options_rejected() -> None:
    svc = _service()
    payload = CustomFieldCreateIn(
        name="Priority", field_type="select", applies_to=["lead"], options=None
    )
    with pytest.raises(AppError) as exc:
        await svc.create_field(payload, workspace_id=_WS)
    assert exc.value.status_code == 422
    svc._repo.create.assert_not_called()


async def test_create_select_with_options_ok() -> None:
    svc = _service()
    payload = CustomFieldCreateIn(
        name="Priority",
        field_type="select",
        applies_to=["lead"],
        options=["Low", "High"],
    )
    await svc.create_field(payload, workspace_id=_WS)
    svc._repo.create.assert_awaited_once()


# --- value-write option validation -----------------------------------------


async def test_set_value_invalid_select_rejected() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("select", ["Low", "High"])
    with pytest.raises(AppError) as exc:
        await svc.set_value(
            workspace_id=_WS,
            field_id=uuid.uuid4(),
            record_kind="lead",
            record_id=uuid.uuid4(),
            value="Urgent",
        )
    assert exc.value.status_code == 422
    svc._repo.set_value.assert_not_called()


async def test_set_value_valid_select_ok() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("select", ["Low", "High"])
    await svc.set_value(
        workspace_id=_WS,
        field_id=uuid.uuid4(),
        record_kind="lead",
        record_id=uuid.uuid4(),
        value="High",
    )
    svc._repo.set_value.assert_awaited_once()


async def test_set_value_multi_select_partial_invalid_rejected() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("multi_select", ["A", "B", "C"])
    with pytest.raises(AppError):
        await svc.set_value(
            workspace_id=_WS,
            field_id=uuid.uuid4(),
            record_kind="deal",
            record_id=uuid.uuid4(),
            value=["A", "Z"],
        )


async def test_set_value_text_field_not_option_checked() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("text", None)
    await svc.set_value(
        workspace_id=_WS,
        field_id=uuid.uuid4(),
        record_kind="lead",
        record_id=uuid.uuid4(),
        value="anything goes",
    )
    svc._repo.set_value.assert_awaited_once()


async def test_set_value_null_clears_without_validation() -> None:
    svc = _service()
    svc._repo.get.return_value = _field("select", ["Low", "High"])
    await svc.set_value(
        workspace_id=_WS,
        field_id=uuid.uuid4(),
        record_kind="lead",
        record_id=uuid.uuid4(),
        value=None,
    )
    svc._repo.set_value.assert_awaited_once()
