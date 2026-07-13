"""Retrying a failed import.

A failed import used to be a dead end: the upload token and the column mapping
lived only in the Celery message, which dies with the task, so the user had to
upload the file again and remap every column. The job row now keeps both.

What is refused matters more than what is allowed — a retry that replays the
wrong thing is worse than no retry at all.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.exceptions import AppError
from app.modules.csvio.service import CsvJobService

CONFIG = {
    "mappings": [{"column": "Email", "target": "email"}],
    "dedupe_on_match": "skip",
    "defaults": {},
    "no_header": False,
    "sheet": None,
    "row_edits": {},
    "deleted_rows": [],
}


def _job(**overrides):
    job = MagicMock()
    job.kind = "import"
    job.status = "failed"
    job.upload_token = "ws/upload.csv"
    job.import_config = dict(CONFIG)
    job.processed = 0
    for key, value in overrides.items():
        setattr(job, key, value)
    return job


def _service(job):
    svc = CsvJobService(MagicMock())
    svc.get_job = AsyncMock(return_value=job)
    svc._repo = MagicMock()
    svc._repo.requeue = AsyncMock(return_value=_job(status="pending"))
    return svc


@pytest.mark.asyncio
async def test_a_failed_import_with_its_settings_is_retryable() -> None:
    svc = _service(_job())
    job = await svc.load_retryable_import(uuid.uuid7(), uuid.uuid7())
    assert job.upload_token == "ws/upload.csv"
    assert job.import_config["mappings"][0]["target"] == "email"


@pytest.mark.asyncio
async def test_loading_a_retryable_import_does_not_mutate_it() -> None:
    """Validation runs before the source file is checked, so it must not write."""
    svc = _service(_job())
    await svc.load_retryable_import(uuid.uuid7(), uuid.uuid7())
    svc._repo.requeue.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_export_cannot_be_retried() -> None:
    svc = _service(_job(kind="export"))
    with pytest.raises(AppError, match="Only an import"):
        await svc.load_retryable_import(uuid.uuid7(), uuid.uuid7())


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "running", "pending"])
async def test_only_a_failed_import_can_be_retried(status: str) -> None:
    """A completed job would duplicate rows; a running one is already working."""
    svc = _service(_job(status=status))
    with pytest.raises(AppError) as excinfo:
        await svc.load_retryable_import(uuid.uuid7(), uuid.uuid7())
    assert excinfo.value.status_code == 409
    assert status in str(excinfo.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [("upload_token", None), ("upload_token", ""), ("import_config", None), ("import_config", {})],
)
async def test_an_import_from_before_migration_036_is_not_retryable(field, value) -> None:
    """No settings were stored, so there is nothing to replay."""
    svc = _service(_job(**{field: value}))
    with pytest.raises(AppError) as excinfo:
        await svc.load_retryable_import(uuid.uuid7(), uuid.uuid7())
    assert excinfo.value.status_code == 422
    assert "upload the file again" in str(excinfo.value)


@pytest.mark.asyncio
async def test_requeue_puts_the_job_back_to_pending() -> None:
    svc = _service(_job())
    job = await svc.requeue_import(uuid.uuid7(), uuid.uuid7())
    assert job.status == "pending"
    svc._repo.requeue.assert_awaited_once()


@pytest.mark.asyncio
async def test_requeue_on_a_vanished_job_is_a_404() -> None:
    svc = _service(_job())
    svc._repo.requeue = AsyncMock(return_value=None)
    with pytest.raises(AppError) as excinfo:
        await svc.requeue_import(uuid.uuid7(), uuid.uuid7())
    assert excinfo.value.status_code == 404


def test_the_stored_config_matches_the_task_signature() -> None:
    """import_config is splatted into the task, so its keys are the parameters.

    A rename on either side would otherwise fail only at retry time, in a worker.
    """
    import inspect

    from app.workers.tasks.csvio import import_run

    parameters = inspect.signature(import_run.run).parameters
    for key in CONFIG:
        assert key in parameters, f"import_config key {key!r} is not a task parameter"
