from __future__ import annotations

import datetime
import uuid
from typing import TYPE_CHECKING, Any, Literal, Optional

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from app.modules.tag.schemas import TagOut

VALID_STATUSES = {"Qualified", "Hot", "Warm", "Natural", "Cold"}


class LeadCreateIn(BaseModel):
    # Optional {custom_field_id: value} map; required fields enforced on create.
    custom_fields: Optional[dict[str, Any]] = None
    first_name: str = Field(..., min_length=1, max_length=512)
    middle_name: Optional[str] = Field(default=None, max_length=512)
    last_name: str = Field(..., min_length=1, max_length=512)
    company_name: Optional[str] = None
    title: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    linkedin_url: Optional[str] = None
    status: str = "Natural"
    source: Optional[str] = None
    deal_potential_cents: Optional[int] = Field(default=None, ge=0)
    currency: str = "USD"
    notes: Optional[str] = None
    next_action: Optional[str] = None
    image_url: Optional[str] = None


class LeadUpdateIn(BaseModel):
    first_name: Optional[str] = Field(default=None, min_length=1, max_length=512)
    middle_name: Optional[str] = Field(default=None, max_length=512)
    last_name: Optional[str] = Field(default=None, min_length=1, max_length=512)
    company_name: Optional[str] = None
    title: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    linkedin_url: Optional[str] = None
    status: Optional[str] = None
    source: Optional[str] = None
    deal_potential_cents: Optional[int] = Field(default=None, ge=0)
    currency: Optional[str] = None
    notes: Optional[str] = None
    next_action: Optional[str] = None
    image_url: Optional[str] = None
    owner_user_id: Optional[uuid.UUID] = None
    account_id: Optional[uuid.UUID] = None


class LeadOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    owner_user_id: uuid.UUID
    first_name: str
    middle_name: Optional[str] = None
    last_name: str
    full_name: str
    company_name: Optional[str] = None
    title: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    linkedin_url: Optional[str] = None
    status: str
    source: Optional[str] = None
    deal_potential_cents: Optional[int] = None
    currency: str
    notes: Optional[str] = None
    next_action: Optional[str] = None
    image_url: Optional[str] = None
    last_activity_at: Optional[datetime.datetime] = None
    account_id: Optional[uuid.UUID] = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    tags: list[Any] = []


class LeadListOut(BaseModel):
    items: list[LeadOut]
    next_cursor: Optional[str] = None
    total: int


class ConvertToDealOut(BaseModel):
    prefill: dict[str, Any]


class BulkActionIn(BaseModel):
    action: Literal["delete", "assign_owner", "export", "tag"]
    ids: list[uuid.UUID] = Field(..., min_length=1, max_length=5000)
    owner_user_id: Optional[uuid.UUID] = None
    tag_name: Optional[str] = Field(default=None, min_length=1, max_length=128)


class LeadImportRowResult(BaseModel):
    row: int
    full_name: str
    ok: bool
    error: Optional[str] = None
    id: Optional[uuid.UUID] = None


class LeadImportOut(BaseModel):
    imported: int
    failed: int
    total: int
    results: list[LeadImportRowResult]


class BulkResultItem(BaseModel):
    id: uuid.UUID
    ok: bool
    error: Optional[str] = None


class BulkActionOut(BaseModel):
    results: list[BulkResultItem]
    succeeded: int
    failed: int
