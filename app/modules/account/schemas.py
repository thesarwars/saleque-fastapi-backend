from __future__ import annotations

import datetime
import uuid
from typing import Any, Optional

from pydantic import BaseModel, Field

VALID_STATUSES = {"Seed", "Prospect", "Customer", "Churned"}


class AccountCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=512)
    region: Optional[str] = None
    industry: Optional[str] = None
    segment: Optional[str] = None
    status: str = "Seed"
    size_employees: Optional[int] = Field(default=None, ge=0)
    revenue_cents: Optional[int] = Field(default=None, ge=0)
    email: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None
    image_url: Optional[str] = None
    manager_user_id: Optional[uuid.UUID] = None


class AccountUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=512)
    region: Optional[str] = None
    industry: Optional[str] = None
    segment: Optional[str] = None
    status: Optional[str] = None
    size_employees: Optional[int] = Field(default=None, ge=0)
    revenue_cents: Optional[int] = Field(default=None, ge=0)
    email: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None
    image_url: Optional[str] = None
    manager_user_id: Optional[uuid.UUID] = None
    owner_user_id: Optional[uuid.UUID] = None


class AccountOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    owner_user_id: uuid.UUID
    manager_user_id: Optional[uuid.UUID] = None
    name: str
    region: Optional[str] = None
    industry: Optional[str] = None
    segment: Optional[str] = None
    status: str
    size_employees: Optional[int] = None
    revenue_cents: Optional[int] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None
    image_url: Optional[str] = None
    last_activity_at: Optional[datetime.datetime] = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    tags: list[Any] = []


class AccountListOut(BaseModel):
    items: list[AccountOut]
    next_cursor: Optional[str] = None
    total: int
