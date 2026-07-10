from __future__ import annotations

import datetime
import uuid
from typing import Any, Optional

from pydantic import BaseModel, Field

VALID_PRIORITIES: set[str] = {"High", "Medium", "Low"}
VALID_PARENT_KINDS: set[str] = {"lead", "account", "deal"}


class TaskCreateIn(BaseModel):
    # Optional {custom_field_id: value} map; required fields enforced on create.
    custom_fields: Optional[dict[str, Any]] = None
    # Required
    pipeline_id: uuid.UUID
    stage_id: uuid.UUID
    name: str = Field(..., min_length=1, max_length=512)
    # Optional
    priority: str = "Medium"
    assignee_user_id: Optional[uuid.UUID] = None
    parent_kind: Optional[str] = None
    parent_id: Optional[uuid.UUID] = None
    description: Optional[str] = None
    due_at: Optional[datetime.datetime] = None
    estimate_seconds: Optional[int] = Field(default=None, ge=0)
    owner_user_id: Optional[uuid.UUID] = None


class TaskUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=512)
    pipeline_id: Optional[uuid.UUID] = None
    stage_id: Optional[uuid.UUID] = None
    priority: Optional[str] = None
    assignee_user_id: Optional[uuid.UUID] = None
    parent_kind: Optional[str] = None
    parent_id: Optional[uuid.UUID] = None
    description: Optional[str] = None
    due_at: Optional[datetime.datetime] = None
    estimate_seconds: Optional[int] = Field(default=None, ge=0)
    owner_user_id: Optional[uuid.UUID] = None
    # NOTE: spent_seconds and completed_at are NOT settable via PATCH — they are
    # mutated only by the timer/* and complete endpoints.


class TaskOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    owner_user_id: uuid.UUID
    assignee_user_id: Optional[uuid.UUID] = None
    parent_kind: Optional[str] = None
    parent_id: Optional[uuid.UUID] = None
    name: str
    description: Optional[str] = None
    priority: str
    pipeline_id: uuid.UUID
    stage_id: uuid.UUID
    due_at: Optional[datetime.datetime] = None
    estimate_seconds: Optional[int] = None
    spent_seconds: int
    completed_at: Optional[datetime.datetime] = None
    recurring_rule: Optional[str] = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    # Enriched in service. started_at of the caller's currently-running timer on
    # this task (None when no timer is running). Lets the client rehydrate a live
    # timer after a page refresh.
    running_timer_started_at: Optional[datetime.datetime] = None
    # Stored only — enriched in service.
    tags: list[Any] = []


class TaskListOut(BaseModel):
    items: list[TaskOut]
    next_cursor: Optional[str] = None
    total: int


class BoardStageOut(BaseModel):
    id: uuid.UUID
    name: str
    color: Optional[str] = None
    tasks: list[TaskOut] = []
    next_cursor: Optional[str] = None


class BoardOut(BaseModel):
    stages: list[BoardStageOut]


# --- Timer ---------------------------------------------------------------


class AutoStoppedOut(BaseModel):
    task_id: uuid.UUID
    seconds: int
    ended_at: datetime.datetime


class TimerStartOut(BaseModel):
    task_id: uuid.UUID
    started_at: datetime.datetime
    auto_stopped: list[AutoStoppedOut] = []


class TimerStopOut(BaseModel):
    task_id: uuid.UUID
    ended_at: datetime.datetime
    seconds: int
    total_spent_seconds: int
