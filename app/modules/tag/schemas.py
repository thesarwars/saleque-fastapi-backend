from __future__ import annotations

import uuid
from typing import Optional

from pydantic import BaseModel, Field


class TagCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    color: Optional[str] = Field(default=None, max_length=32)


class TagOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    color: Optional[str] = None


class TagListOut(BaseModel):
    items: list[TagOut]
    total: int
    has_more: bool


class RecordTagIn(BaseModel):
    tag_id: Optional[uuid.UUID] = None
    name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    color: Optional[str] = Field(default=None, max_length=32)
