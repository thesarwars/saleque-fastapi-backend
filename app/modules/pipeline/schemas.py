from __future__ import annotations

import uuid
from typing import Optional

from pydantic import BaseModel, Field


class StageCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    color: Optional[str] = Field(default=None, max_length=32)
    position: int = Field(default=0, ge=0)
    is_default: bool = False
    is_terminal: bool = False
    win: bool = False


class StageUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    color: Optional[str] = None
    position: Optional[int] = Field(default=None, ge=0)
    is_default: Optional[bool] = None
    is_terminal: Optional[bool] = None
    win: Optional[bool] = None


class StageReorderItem(BaseModel):
    id: uuid.UUID
    position: int = Field(..., ge=0)


class StageReorderIn(BaseModel):
    stages: list[StageReorderItem] = Field(..., min_length=1)


class PipelineStageOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    pipeline_id: uuid.UUID
    name: str
    color: Optional[str] = None
    position: int
    is_default: bool
    is_terminal: bool
    win: bool


class PipelineCreateIn(BaseModel):
    kind: str = Field(..., pattern="^(deal|task)$")
    name: str = Field(..., min_length=1, max_length=128)
    is_default: bool = False


class PipelineUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    is_default: Optional[bool] = None


class PipelineOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    workspace_id: uuid.UUID
    kind: str
    name: str
    is_default: bool
    stages: list[PipelineStageOut] = []
