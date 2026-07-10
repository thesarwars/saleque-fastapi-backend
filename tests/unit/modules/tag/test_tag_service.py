"""Unit tests for TagService (EPIC-09 / STORY-041).

Repo mocked. Focus:
- creating a tag with an existing name is rejected (409)
- creating a new tag delegates to the repo
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.core.exceptions import AppError
from app.modules.tag.service import TagService

_WS = uuid.uuid7()


def _service() -> TagService:
    svc = TagService(AsyncMock())
    svc._repo = AsyncMock()
    return svc


async def test_create_duplicate_tag_rejected() -> None:
    svc = _service()
    svc._repo.get_by_name.return_value = SimpleNamespace(id=uuid.uuid7(), name="vip")
    with pytest.raises(AppError) as exc:
        await svc.create_tag(workspace_id=_WS, name="vip")
    assert exc.value.status_code == 409
    svc._repo.create.assert_not_called()


async def test_create_new_tag_ok() -> None:
    svc = _service()
    svc._repo.get_by_name.return_value = None
    await svc.create_tag(workspace_id=_WS, name="vip", color="#ff0000")
    svc._repo.create.assert_awaited_once()


# --- inline-create RBAC on tag_record (STORY-041) --------------------------


async def test_inline_create_without_permission_blocked() -> None:
    svc = _service()
    svc._repo.get_by_name.return_value = None  # tag doesn't exist → would create
    with pytest.raises(AppError) as exc:
        await svc.tag_record(
            workspace_id=_WS,
            record_kind="lead",
            record_id=uuid.uuid7(),
            name="brand-new",
            allow_create=False,
        )
    assert exc.value.status_code == 403
    svc._repo.create.assert_not_called()
    svc._repo.add_to_record.assert_not_called()


async def test_inline_create_with_permission_ok() -> None:
    svc = _service()
    svc._repo.get_by_name.return_value = None
    svc._repo.create.return_value = SimpleNamespace(id=uuid.uuid7(), name="brand-new")
    await svc.tag_record(
        workspace_id=_WS,
        record_kind="lead",
        record_id=uuid.uuid7(),
        name="brand-new",
        allow_create=True,
    )
    svc._repo.create.assert_awaited_once()
    svc._repo.add_to_record.assert_awaited_once()


async def test_attach_existing_tag_unaffected_by_create_perm() -> None:
    # Attaching an existing tag (by name) does not require create permission.
    svc = _service()
    svc._repo.get_by_name.return_value = SimpleNamespace(id=uuid.uuid7(), name="vip")
    await svc.tag_record(
        workspace_id=_WS,
        record_kind="lead",
        record_id=uuid.uuid7(),
        name="vip",
        allow_create=False,
    )
    svc._repo.create.assert_not_called()
    svc._repo.add_to_record.assert_awaited_once()
