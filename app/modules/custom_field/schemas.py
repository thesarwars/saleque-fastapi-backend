from __future__ import annotations

import uuid
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

FieldType = Literal[
    "text", "number", "boolean", "date", "single_select", "multi_select"
]

VALID_FIELD_TYPES = {
    "text", "number", "boolean", "date", "single_select", "multi_select"
}


class CustomFieldCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    field_type: FieldType
    is_required: bool = False
    applies_to: list[str] = Field(..., min_length=1)
    options: Optional[list[str]] = None


class CustomFieldUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    field_type: Optional[FieldType] = None
    is_required: Optional[bool] = None
    applies_to: Optional[list[str]] = None
    options: Optional[list[str]] = None
    position: Optional[int] = None
    # When removing an existing select option, the caller must opt in: the
    # affected stored values are reassigned to NULL only when this is true.
    confirm_option_removal: bool = False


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
