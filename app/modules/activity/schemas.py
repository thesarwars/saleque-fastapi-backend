from __future__ import annotations

import datetime
import uuid
from typing import Any, Optional

from pydantic import BaseModel, Field

VALID_KINDS = {"note", "email", "call", "meeting", "task_completed", "status_change"}


class ActivityCreateIn(BaseModel):
    parent_kind: str = Field(..., pattern="^(lead|account|deal|task|unmatched)$")
    parent_id: Optional[uuid.UUID] = None
    kind: str
    direction: Optional[str] = Field(default=None, pattern="^(inbound|outbound)$")
    subject: Optional[str] = None
    body: Optional[str] = None
    payload: Optional[dict[str, Any]] = None
    occurred_at: Optional[datetime.datetime] = None


class ActivityUpdateIn(BaseModel):
    body: str = Field(..., min_length=1)


class ActivityOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    workspace_id: uuid.UUID
    actor_user_id: Optional[uuid.UUID] = None
    parent_kind: str
    parent_id: Optional[uuid.UUID] = None
    kind: str
    direction: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    payload: Optional[Any] = None
    occurred_at: datetime.datetime
    created_at: datetime.datetime
    updated_at: datetime.datetime


class ActivityListOut(BaseModel):
    items: list[ActivityOut]
    next_cursor: Optional[str] = None
    total: int
