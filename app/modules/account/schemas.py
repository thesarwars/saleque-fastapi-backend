from __future__ import annotations

import datetime
import uuid
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

VALID_STATUSES = {"Champion", "Strategic", "Growth", "Seed"}


class AccountCreateIn(BaseModel):
    # Optional {custom_field_id: value} map; required fields enforced on create.
    custom_fields: Optional[dict[str, Any]] = None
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
    contacts_count: int = 0
    open_deals: int = 0
    pipeline_value_cents: int = 0


class AccountListOut(BaseModel):
    items: list[AccountOut]
    next_cursor: Optional[str] = None
    total: int


class BulkActionIn(BaseModel):
    action: Literal["delete", "assign_owner", "export", "tag"]
    ids: list[uuid.UUID] = Field(..., min_length=1, max_length=500)
    owner_user_id: Optional[uuid.UUID] = None
    tag_name: Optional[str] = Field(default=None, min_length=1, max_length=128)


class BulkResultItem(BaseModel):
    id: uuid.UUID
    ok: bool
    error: Optional[str] = None


class BulkActionOut(BaseModel):
    results: list[BulkResultItem]
    succeeded: int
    failed: int
