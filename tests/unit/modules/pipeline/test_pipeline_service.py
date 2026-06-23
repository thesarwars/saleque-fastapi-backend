"""Unit tests for PipelineService delete guards (EPIC-09 / STORY-039).

The repository and session are mocked — no DB connection. Focus:
- default stage / default pipeline cannot be deleted
- a stage / pipeline that records still reference cannot be deleted
- happy-path deletes soft-delete via the repo
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.exceptions import AppError
from app.modules.pipeline.service import PipelineService

_WS = uuid.uuid7()


def _service(*, ref_count: int = 0) -> PipelineService:
    session = AsyncMock()
    # self._session.execute(...) is awaited and the result's .scalar() returns
    # the reference count.
    session.execute = AsyncMock(
        return_value=MagicMock(scalar=MagicMock(return_value=ref_count))
    )
    svc = PipelineService(session)
    svc._repo = AsyncMock()
    return svc


def _pipeline(*, is_default: bool = False, kind: str = "deal") -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid7(), kind=kind, is_default=is_default)


def _stage(*, is_default: bool = False, is_terminal: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid7(), is_default=is_default, is_terminal=is_terminal
    )


# --- stage deletes ---------------------------------------------------------


async def test_delete_default_stage_blocked() -> None:
    svc = _service()
    svc._repo.get.return_value = _pipeline()
    svc._repo.get_stage.return_value = _stage(is_default=True)
    with pytest.raises(AppError) as exc:
        await svc.delete_stage(uuid.uuid7(), uuid.uuid7(), workspace_id=_WS)
    assert exc.value.status_code == 409
    svc._repo.soft_delete_stage.assert_not_called()


async def test_delete_terminal_stage_blocked() -> None:
    # Terminal stages (e.g. Closed Won/Lost, Done) are seeded and must not be
    # deletable even though is_default may not be set on every code path.
    svc = _service()
    svc._repo.get.return_value = _pipeline()
    svc._repo.get_stage.return_value = _stage(is_default=False, is_terminal=True)
    with pytest.raises(AppError) as exc:
        await svc.delete_stage(uuid.uuid7(), uuid.uuid7(), workspace_id=_WS)
    assert exc.value.status_code == 409
    svc._repo.soft_delete_stage.assert_not_called()


async def test_delete_referenced_stage_blocked() -> None:
    svc = _service(ref_count=3)
    svc._repo.get.return_value = _pipeline()
    svc._repo.get_stage.return_value = _stage(is_default=False)
    with pytest.raises(AppError) as exc:
        await svc.delete_stage(uuid.uuid7(), uuid.uuid7(), workspace_id=_WS)
    assert exc.value.status_code == 409
    assert "record" in exc.value.message
    svc._repo.soft_delete_stage.assert_not_called()


async def test_delete_unreferenced_stage_ok() -> None:
    svc = _service(ref_count=0)
    svc._repo.get.return_value = _pipeline()
    stage = _stage(is_default=False)
    svc._repo.get_stage.return_value = stage
    await svc.delete_stage(uuid.uuid7(), uuid.uuid7(), workspace_id=_WS)
    svc._repo.soft_delete_stage.assert_awaited_once_with(stage)


# --- pipeline deletes ------------------------------------------------------


async def test_delete_default_pipeline_blocked() -> None:
    svc = _service()
    svc._repo.get.return_value = _pipeline(is_default=True)
    with pytest.raises(AppError) as exc:
        await svc.delete(uuid.uuid7(), workspace_id=_WS)
    assert exc.value.status_code == 409
    svc._repo.soft_delete.assert_not_called()


async def test_delete_referenced_pipeline_blocked() -> None:
    svc = _service(ref_count=1)
    svc._repo.get.return_value = _pipeline(is_default=False)
    with pytest.raises(AppError) as exc:
        await svc.delete(uuid.uuid7(), workspace_id=_WS)
    assert exc.value.status_code == 409
    svc._repo.soft_delete.assert_not_called()


async def test_delete_unreferenced_pipeline_ok() -> None:
    svc = _service(ref_count=0)
    pipeline = _pipeline(is_default=False)
    svc._repo.get.return_value = pipeline
    await svc.delete(uuid.uuid7(), workspace_id=_WS)
    svc._repo.soft_delete.assert_awaited_once_with(pipeline)


# --- win_stage_ids -----------------------------------------------------------


def _svc_for_win_stage_ids(*, repo_return: set[uuid.UUID]) -> PipelineService:
    """Build a PipelineService with a mocked repo for win_stage_ids tests."""
    session = AsyncMock()
    svc = PipelineService(session)
    svc._repo = AsyncMock()
    svc._repo.win_stage_ids = AsyncMock(return_value=repo_return)
    return svc


async def test_win_stage_ids_multiple_pipelines() -> None:
    """win_stage_ids returns all win-stage ids across multiple pipelines."""
    stage_a = uuid.uuid7()
    stage_b = uuid.uuid7()
    expected = {stage_a, stage_b}
    svc = _svc_for_win_stage_ids(repo_return=expected)

    result = await svc.win_stage_ids(_WS)

    assert result == expected
    svc._repo.win_stage_ids.assert_awaited_once_with(_WS)


async def test_win_stage_ids_no_win_stages_returns_empty_set() -> None:
    """win_stage_ids returns an empty set when no stages have win=true."""
    svc = _svc_for_win_stage_ids(repo_return=set())

    result = await svc.win_stage_ids(_WS)

    assert result == set()
    svc._repo.win_stage_ids.assert_awaited_once_with(_WS)
