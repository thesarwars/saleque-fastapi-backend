"""A csvio task must always leave its job row in a terminal state.

The failure that motivated this: the API began sending a `sheet` argument the
deployed worker did not accept. Celery raised while binding the arguments, so
the task body never ran, nothing marked the job, and it sat at 'pending'
forever still claiming to be queued.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.workers.tasks.csvio import CsvJobTask, import_run


def _kwargs(**overrides):
    base = {
        "job_id": str(uuid.uuid7()),
        "organization_id": str(uuid.uuid7()),
        "workspace_id": str(uuid.uuid7()),
        "user_id": str(uuid.uuid7()),
        "record_type": "lead",
        "upload_token": "ws/upload.csv",
        "mappings": [],
        "dedupe_on_match": "skip",
        "defaults": {},
    }
    base.update(overrides)
    return base


def test_the_import_task_uses_the_guarding_base() -> None:
    assert isinstance(import_run, CsvJobTask)


def test_an_unknown_keyword_raises_before_the_task_body_runs() -> None:
    """Reproduces the bug: a newer API sends an argument this worker lacks.

    The body never runs, which is why its own error handling could not help.
    """
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        import_run.run(**_kwargs(some_new_argument="v2"))


def test_celery_invokes_on_failure_for_an_unknown_keyword() -> None:
    """The load-bearing claim: Celery's tracer calls on_failure for a bind error.

    Driven through ``Task.apply``, which runs the same tracer the worker uses,
    rather than calling on_failure by hand.
    """
    # `sheet` is a known argument now, so it stands in for the next one the API
    # learns to send before this worker is redeployed.
    kwargs = _kwargs(a_future_argument="v2")

    with patch("app.workers.tasks.csvio._mark_job_failed", new=AsyncMock()) as marker:
        result = import_run.apply(kwargs=kwargs, throw=False)

    assert result.failed()
    assert isinstance(result.result, TypeError)

    marker.assert_awaited_once()
    job_id, workspace_id, message = marker.await_args.args
    assert job_id == kwargs["job_id"]
    assert workspace_id == kwargs["workspace_id"]
    assert "unexpected keyword argument" in message
    assert message.startswith("TypeError:")


def test_a_job_that_already_finished_is_not_overwritten() -> None:
    """on_failure can fire after the body already recorded a terminal state."""
    from app.workers.tasks import csvio as mod

    job = MagicMock()
    job.status = "completed"
    svc = AsyncMock()
    svc.get_job.return_value = job

    session = MagicMock()
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock()

    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    factory.return_value.__aexit__ = AsyncMock()

    with (
        patch.object(mod, "worker_session_factory", factory),
        patch.object(mod, "apply_session_rls", AsyncMock()),
        patch.object(mod, "CsvJobService", return_value=svc),
    ):
        import asyncio

        asyncio.run(mod._mark_job_failed(str(uuid.uuid7()), str(uuid.uuid7()), "boom"))

    svc.mark_failed.assert_not_awaited()


def test_a_pending_job_is_marked_failed() -> None:
    from app.workers.tasks import csvio as mod

    job = MagicMock()
    job.status = "pending"
    svc = AsyncMock()
    svc.get_job.return_value = job

    session = MagicMock()
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock()

    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    factory.return_value.__aexit__ = AsyncMock()

    job_id, ws_id = str(uuid.uuid7()), str(uuid.uuid7())
    with (
        patch.object(mod, "worker_session_factory", factory),
        patch.object(mod, "apply_session_rls", AsyncMock()),
        patch.object(mod, "CsvJobService", return_value=svc),
    ):
        import asyncio

        asyncio.run(mod._mark_job_failed(job_id, ws_id, "TypeError: boom"))

    svc.mark_failed.assert_awaited_once()
    assert svc.mark_failed.await_args.args[2] == "TypeError: boom"


def test_a_failure_with_no_job_id_is_logged_not_raised() -> None:
    """A task invoked positionally has nothing to mark; it must not blow up."""
    with patch("app.workers.tasks.csvio._mark_job_failed", new=AsyncMock()) as marker:
        import_run.on_failure(RuntimeError("x"), "task-id", ("positional",), {}, None)
    marker.assert_not_awaited()


def test_marking_failure_never_raises_out_of_on_failure() -> None:
    """A dead database must not turn a task failure into a worker crash."""
    with patch(
        "app.workers.tasks.csvio._mark_job_failed",
        new=AsyncMock(side_effect=RuntimeError("db down")),
    ):
        import_run.on_failure(RuntimeError("x"), "task-id", (), _kwargs(), None)
