from __future__ import annotations

import uuid
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

VALID_FIELD_TYPES = {"text", "number", "boolean", "date", "select", "multi_select", "url"}


class CustomFieldCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    field_type: Literal["text", "number", "boolean", "date", "select", "multi_select", "url"]
    is_required: bool = False
    applies_to: list[str] = Field(..., min_length=1)
    options: Optional[list[str]] = None


class CustomFieldUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    is_required: Optional[bool] = None
    applies_to: Optional[list[str]] = None
    options: Optional[list[str]] = None
    position: Optional[int] = None


class CustomFieldOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    field_type: str
    is_required: bool
    applies_to: list[str]
    options: Optional[Any] = None
    position: int


class CustomFieldListOut(BaseModel):
    items: list[CustomFieldOut]
    total: int
    has_more: bool


class CustomFieldValueIn(BaseModel):
    value: Any


class CustomFieldValueOut(BaseModel):
    model_config = {"from_attributes": True}

    field: CustomFieldOut
    value: Optional[Any] = None
