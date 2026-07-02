from __future__ import annotations

import datetime
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.task.schemas import (
    BoardOut,
    BoardStageOut,
    TaskListOut,
    TaskOut,
    TimerStartOut,
    TimerStopOut,
)
from unittest.mock import MagicMock

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_TASK_ID = uuid.uuid7()
_PIPELINE_ID = uuid.uuid7()
_STAGE_ID = uuid.uuid7()


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


def _make_claims(roles: list[str] | None = None) -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=["owner"] if roles is None else roles,
        jti=str(uuid.uuid7()),
    )


def _make_task_out(**overrides) -> TaskOut:
    now = datetime.datetime.now(datetime.timezone.utc)
    defaults = dict(
        id=_TASK_ID,
        organization_id=_ORG_ID,
        workspace_id=_WS_ID,
        owner_user_id=_USER_ID,
        name="Write the spec",
        pipeline_id=_PIPELINE_ID,
        stage_id=_STAGE_ID,
        priority="Medium",
        spent_seconds=0,
        created_at=now,
        updated_at=now,
    )
    defaults.update(overrides)
    return TaskOut(**defaults)


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    yield session


def _task_app(roles: list[str] | None = None):
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_tasks_no_auth_returns_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/tasks")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_create_task_no_auth_returns_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/tasks",
            json={"pipeline_id": str(_PIPELINE_ID), "stage_id": str(_STAGE_ID), "name": "T"},
        )
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# RBAC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_forbidden_for_empty_roles() -> None:
    app = _task_app(roles=[])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/tasks")
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_viewer_can_list() -> None:
    app = _task_app(roles=["viewer"])
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.list.return_value = TaskListOut(items=[], next_cursor=None, total=0)
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/tasks")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_viewer_cannot_create() -> None:
    app = _task_app(roles=["viewer"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/tasks",
            json={"pipeline_id": str(_PIPELINE_ID), "stage_id": str(_STAGE_ID), "name": "T"},
        )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_member_can_create() -> None:
    app = _task_app(roles=["member"])
    with patch("app.modules.task.api.internal.TaskService") as MockSvc, patch(
        "app.modules.task.api.internal.CustomFieldService"
    ) as MockCF, patch("app.modules.task.api.internal.enqueue_fanout"):
        inst = AsyncMock()
        # create() now returns (task, new_notif_ids)
        inst.create.return_value = (_make_task_out(), [])
        MockSvc.return_value = inst
        MockCF.return_value = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/tasks",
                json={"pipeline_id": str(_PIPELINE_ID), "stage_id": str(_STAGE_ID), "name": "T"},
            )
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_viewer_cannot_start_timer() -> None:
    app = _task_app(roles=["viewer"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/internal/tasks/{_TASK_ID}/timer/start", json={})
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# List + filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_items() -> None:
    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.list.return_value = TaskListOut(items=[_make_task_out()], next_cursor="c1", total=1)
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/tasks")
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["next_cursor"] == "c1"
    assert data["items"][0]["name"] == "Write the spec"


@pytest.mark.asyncio
async def test_list_forwards_filters() -> None:
    app = _task_app()
    assignee = uuid.uuid7()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.list.return_value = TaskListOut(items=[], next_cursor=None, total=0)
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/tasks",
                params={"assignee_user_id": str(assignee), "priority": "High", "parent_kind": "deal"},
            )
        assert response.status_code == 200
        kw = inst.list.call_args.kwargs
        assert kw["assignee_user_id"] == assignee
        assert kw["priority"] == "High"
        assert kw["parent_kind"] == "deal"


# ---------------------------------------------------------------------------
# Create validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_missing_name_422() -> None:
    app = _task_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/tasks",
            json={"pipeline_id": str(_PIPELINE_ID), "stage_id": str(_STAGE_ID)},
        )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_empty_name_422() -> None:
    app = _task_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/tasks",
            json={"pipeline_id": str(_PIPELINE_ID), "stage_id": str(_STAGE_ID), "name": ""},
        )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Get / update / delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_returns_200() -> None:
    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.get.return_value = _make_task_out()
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/tasks/{_TASK_ID}")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_get_not_found_404() -> None:
    from app.core.exceptions import AppError

    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.get.side_effect = AppError("E_NOT_FOUND", "Task not found", status_code=404)
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/tasks/{uuid.uuid7()}")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


@pytest.mark.asyncio
async def test_update_returns_200() -> None:
    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc, patch(
        "app.modules.task.api.internal.enqueue_fanout"
    ):
        inst = AsyncMock()
        # update() now returns (task, new_notif_ids)
        inst.update.return_value = (_make_task_out(name="Renamed"), [])
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/tasks/{_TASK_ID}", json={"name": "Renamed"}
            )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_update_invalid_if_match_400() -> None:
    app = _task_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(
            f"/api/internal/tasks/{_TASK_ID}",
            json={"name": "X"},
            headers={"If-Match": "not-a-datetime"},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_IF_MATCH"


@pytest.mark.asyncio
async def test_update_stale_if_match_409() -> None:
    from app.core.exceptions import AppError

    app = _task_app()
    stale = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)).isoformat()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.update.side_effect = AppError(
            "E_CONFLICT", "Task was modified", status_code=409,
            extra={"current_updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()},
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/tasks/{_TASK_ID}", json={"name": "X"}, headers={"If-Match": stale}
            )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_CONFLICT"
    assert "current_updated_at" in response.json()["error"]


@pytest.mark.asyncio
async def test_delete_returns_204() -> None:
    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.delete.return_value = None
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/tasks/{_TASK_ID}")
    assert response.status_code == 204


# ---------------------------------------------------------------------------
# Complete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_complete_returns_200() -> None:
    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.complete.return_value = _make_task_out()
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/complete", json={})
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_complete_timer_running_409() -> None:
    from app.core.exceptions import AppError

    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.complete.side_effect = AppError(
            "E_TIMER_RUNNING", "Stop the running timer first", status_code=409
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/complete", json={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_TIMER_RUNNING"


# ---------------------------------------------------------------------------
# Timer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timer_start_returns_shape() -> None:
    app = _task_app()
    now = datetime.datetime.now(datetime.timezone.utc)
    other = uuid.uuid7()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.start_timer.return_value = TimerStartOut(
            task_id=_TASK_ID,
            started_at=now,
            auto_stopped=[{"task_id": other, "seconds": 120, "ended_at": now}],
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/timer/start", json={})
    assert response.status_code == 200
    data = response.json()
    assert data["auto_stopped"][0]["task_id"] == str(other)
    assert data["auto_stopped"][0]["seconds"] == 120


@pytest.mark.asyncio
async def test_timer_start_race_returns_409() -> None:
    from sqlalchemy.exc import IntegrityError

    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.start_timer.side_effect = IntegrityError("stmt", {}, Exception("dup"))
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/timer/start", json={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_TIMER_RACE"


@pytest.mark.asyncio
async def test_timer_stop_returns_totals() -> None:
    app = _task_app()
    now = datetime.datetime.now(datetime.timezone.utc)
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.stop_timer.return_value = TimerStopOut(
            task_id=_TASK_ID, ended_at=now, seconds=60, total_spent_seconds=360
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/timer/stop", json={})
    assert response.status_code == 200
    data = response.json()
    assert data["seconds"] == 60
    assert data["total_spent_seconds"] == 360


@pytest.mark.asyncio
async def test_timer_stop_no_running_409() -> None:
    from app.core.exceptions import AppError

    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.stop_timer.side_effect = AppError(
            "E_NO_RUNNING_TIMER", "No running timer", status_code=409
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/timer/stop", json={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_NO_RUNNING_TIMER"


# ---------------------------------------------------------------------------
# Board + me/today
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_board_returns_stage_shape() -> None:
    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.board.return_value = BoardOut(
            stages=[
                BoardStageOut(id=uuid.uuid7(), name="To Do", color=None, tasks=[_make_task_out()], next_cursor=None),
                BoardStageOut(id=uuid.uuid7(), name="Done", color=None, tasks=[], next_cursor=None),
            ]
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/tasks/board")
    assert response.status_code == 200
    data = response.json()
    assert len(data["stages"]) == 2
    assert data["stages"][0]["name"] == "To Do"
    assert len(data["stages"][0]["tasks"]) == 1


@pytest.mark.asyncio
async def test_me_today_returns_200() -> None:
    app = _task_app()
    with patch("app.modules.task.api.internal.TaskService") as MockSvc:
        inst = AsyncMock()
        inst.me_today.return_value = TaskListOut(items=[_make_task_out()], next_cursor=None, total=1)
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/tasks/me/today")
        assert response.status_code == 200
        assert response.json()["total"] == 1
        # the endpoint passes the caller's id as assignee
        kw = inst.me_today.call_args.kwargs
        assert kw["user_id"] == _USER_ID


# ---------------------------------------------------------------------------
# Search index enqueue — post-commit wiring (T4 STORY-053)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_task_enqueues_search_upsert() -> None:
    """create_task calls enqueue_search_index('task', task.id, ws, 'upsert') after commit."""
    app = _task_app(roles=["member"])
    task_id = uuid.uuid7()
    task_out = _make_task_out(id=task_id)

    with patch("app.modules.task.api.internal.TaskService") as MockSvc, patch(
        "app.modules.task.api.internal.CustomFieldService"
    ) as MockCF, patch(
        "app.modules.task.api.internal.enqueue_fanout"
    ), patch(
        "app.modules.task.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        inst = AsyncMock()
        # MagicMock treats 'name' as a special constructor arg; set via attribute.
        task_model = MagicMock(spec=object)
        task_model.id = task_id
        task_model.name = "T"
        task_model.assignee_user_id = None
        inst.create.return_value = (task_model, [])
        MockSvc.return_value = inst
        MockCF.return_value = AsyncMock()
        # model_validate must succeed — return the pre-built TaskOut
        with patch("app.modules.task.api.internal.TaskOut") as MockTO:
            MockTO.model_validate.return_value = task_out
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.post(
                    "/api/internal/tasks",
                    json={
                        "pipeline_id": str(_PIPELINE_ID),
                        "stage_id": str(_STAGE_ID),
                        "name": "T",
                    },
                )

    assert response.status_code == 201
    mock_enqueue.assert_called_once_with("task", task_id, _WS_ID, "upsert")


@pytest.mark.asyncio
async def test_delete_task_enqueues_search_delete() -> None:
    """delete_task calls enqueue_search_index('task', task_id, ws, 'delete') after commit."""
    app = _task_app()

    with patch("app.modules.task.api.internal.TaskService") as MockSvc, patch(
        "app.modules.task.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        inst = AsyncMock()
        inst.delete.return_value = None
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/tasks/{_TASK_ID}")

    assert response.status_code == 204
    mock_enqueue.assert_called_once_with("task", _TASK_ID, _WS_ID, "delete")


@pytest.mark.asyncio
async def test_complete_task_enqueues_search_upsert() -> None:
    """complete_task calls enqueue_search_index('task', task_id, ws, 'upsert') after commit."""
    app = _task_app()

    with patch("app.modules.task.api.internal.TaskService") as MockSvc, patch(
        "app.modules.task.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        inst = AsyncMock()
        inst.complete.return_value = _make_task_out()
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/complete", json={})

    assert response.status_code == 200
    mock_enqueue.assert_called_once_with("task", _TASK_ID, _WS_ID, "upsert")


# ---------------------------------------------------------------------------
# Spawn-next-occurrence enqueue — post-commit wiring (EPIC-19 / STORY-073, T4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_complete_task_enqueues_spawn_when_recurring_and_spawn_on_completed() -> None:
    """A recurring task with spawn_on='completed_at' enqueues the spawn worker."""
    app = _task_app()

    with patch("app.modules.task.api.internal.TaskService") as MockSvc, patch(
        "app.modules.task.api.internal.enqueue_search_index"
    ), patch(
        "app.modules.task.api.internal.enqueue_spawn_next_occurrence"
    ) as mock_spawn:
        inst = AsyncMock()
        inst.complete.return_value = _make_task_out(
            recurring_rule="FREQ=DAILY",
            recurrence_enabled=True,
            recurrence_spawn_on="completed_at",
        )
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/complete", json={})

    assert response.status_code == 200
    mock_spawn.assert_called_once_with(_TASK_ID, _WS_ID, _ORG_ID)


@pytest.mark.asyncio
async def test_complete_task_does_not_enqueue_spawn_for_non_recurring() -> None:
    """A non-recurring task (recurring_rule=None) must NOT enqueue the spawn worker."""
    app = _task_app()

    with patch("app.modules.task.api.internal.TaskService") as MockSvc, patch(
        "app.modules.task.api.internal.enqueue_search_index"
    ), patch(
        "app.modules.task.api.internal.enqueue_spawn_next_occurrence"
    ) as mock_spawn:
        inst = AsyncMock()
        inst.complete.return_value = _make_task_out(recurring_rule=None)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/complete", json={})

    assert response.status_code == 200
    mock_spawn.assert_not_called()


@pytest.mark.asyncio
async def test_complete_task_does_not_enqueue_spawn_for_due_at_mode() -> None:
    """A recurring task with spawn_on='due_at' is NOT spawned on complete —
    it is picked up by the tasks.recurrence_due_sweep beat entry instead."""
    app = _task_app()

    with patch("app.modules.task.api.internal.TaskService") as MockSvc, patch(
        "app.modules.task.api.internal.enqueue_search_index"
    ), patch(
        "app.modules.task.api.internal.enqueue_spawn_next_occurrence"
    ) as mock_spawn:
        inst = AsyncMock()
        inst.complete.return_value = _make_task_out(
            recurring_rule="FREQ=DAILY", recurrence_spawn_on="due_at"
        )
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/complete", json={})

    assert response.status_code == 200
    mock_spawn.assert_not_called()


@pytest.mark.asyncio
async def test_complete_task_does_not_enqueue_spawn_when_recurrence_disabled() -> None:
    """recurrence_enabled=False (the off switch) must NOT enqueue the spawn worker."""
    app = _task_app()

    with patch("app.modules.task.api.internal.TaskService") as MockSvc, patch(
        "app.modules.task.api.internal.enqueue_search_index"
    ), patch(
        "app.modules.task.api.internal.enqueue_spawn_next_occurrence"
    ) as mock_spawn:
        inst = AsyncMock()
        inst.complete.return_value = _make_task_out(
            recurring_rule="FREQ=DAILY",
            recurrence_enabled=False,
            recurrence_spawn_on="completed_at",
        )
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/tasks/{_TASK_ID}/complete", json={})

    assert response.status_code == 200
    mock_spawn.assert_not_called()
