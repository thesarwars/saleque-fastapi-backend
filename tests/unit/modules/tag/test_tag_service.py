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

_WS = uuid.uuid4()


def _service() -> TagService:
    svc = TagService(AsyncMock())
    svc._repo = AsyncMock()
    return svc


async def test_create_duplicate_tag_rejected() -> None:
    svc = _service()
    svc._repo.get_by_name.return_value = SimpleNamespace(id=uuid.uuid4(), name="vip")
    with pytest.raises(AppError) as exc:
        await svc.create_tag(workspace_id=_WS, name="vip")
    assert exc.value.status_code == 409
    svc._repo.create.assert_not_called()


async def test_create_new_tag_ok() -> None:
    svc = _service()
    svc._repo.get_by_name.return_value = None
    await svc.create_tag(workspace_id=_WS, name="vip", color="#ff0000")
    svc._repo.create.assert_awaited_once()
