from __future__ import annotations

import datetime
import uuid
from typing import Any, Optional

from pydantic import BaseModel, Field

VALID_PRIORITIES: set[str] = {"High", "Medium", "Low"}


class DealCreateIn(BaseModel):
    # Optional {custom_field_id: value} map; required fields enforced on create.
    custom_fields: Optional[dict[str, Any]] = None
    # Required fields
    pipeline_id: uuid.UUID
    stage_id: uuid.UUID
    name: str = Field(..., min_length=1, max_length=512)
    # Optional fields with defaults
    amount_cents: int = Field(default=0, ge=0)
    currency: str = "USD"
    priority: str = "Medium"
    source: Optional[str] = None
    contact_name: Optional[str] = None
    contact_email: Optional[str] = None
    close_date: Optional[datetime.date] = None
    win_probability: Optional[int] = Field(default=None, ge=0, le=100)
    account_id: Optional[uuid.UUID] = None
    linked_lead_id: Optional[uuid.UUID] = None
    owner_user_id: Optional[uuid.UUID] = None


class DealUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=512)
    pipeline_id: Optional[uuid.UUID] = None
    stage_id: Optional[uuid.UUID] = None
    amount_cents: Optional[int] = Field(default=None, ge=0)
    currency: Optional[str] = None
    priority: Optional[str] = None
    source: Optional[str] = None
    contact_name: Optional[str] = None
    contact_email: Optional[str] = None
    close_date: Optional[datetime.date] = None
    win_probability: Optional[int] = Field(default=None, ge=0, le=100)
    account_id: Optional[uuid.UUID] = None
    linked_lead_id: Optional[uuid.UUID] = None
    owner_user_id: Optional[uuid.UUID] = None


class DealOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    owner_user_id: uuid.UUID
    account_id: Optional[uuid.UUID] = None
    linked_lead_id: Optional[uuid.UUID] = None
    name: str
    amount_cents: int
    currency: str
    pipeline_id: uuid.UUID
    stage_id: uuid.UUID
    priority: str
    source: Optional[str] = None
    contact_name: Optional[str] = None
    contact_email: Optional[str] = None
    close_date: Optional[datetime.date] = None
    closed_at: Optional[datetime.datetime] = None
    close_reason: Optional[str] = None
    win_probability: Optional[int] = None
    last_activity_at: Optional[datetime.datetime] = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    # Stored only — not computed here (EPIC-12)
    tags: list[Any] = []
    # ai_insights references stored only
    ai_insights: list[Any] = []


class DealListOut(BaseModel):
    items: list[DealOut]
    next_cursor: Optional[str] = None
    total: int


class BoardStageOut(BaseModel):
    id: uuid.UUID
    name: str
    color: Optional[str] = None
    deals: list[DealOut] = []
    next_cursor: Optional[str] = None


class BoardOut(BaseModel):
    stages: list[BoardStageOut]


class WinIn(BaseModel):
    close_reason: Optional[str] = None


class LoseIn(BaseModel):
    close_reason: str = Field(
        ..., min_length=1, description="close_reason is required for a lost deal"
    )
