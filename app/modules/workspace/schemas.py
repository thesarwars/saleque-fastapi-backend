from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel, Field


class WorkspaceCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    timezone: str | None = None
    currency: str | None = None
    locale: str | None = None
    date_format: str | None = None


class WorkspaceUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    timezone: str | None = None
    currency: str | None = None
    locale: str | None = None
    date_format: str | None = None


class WorkspaceOut(BaseModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    name: str
    slug: str
    is_default: bool
    timezone: str
    currency: str
    locale: str
    date_format: str

    model_config = {"from_attributes": True}


class OrganizationCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)


class OrgWithWorkspacesOut(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    workspaces: list[WorkspaceOut]

    model_config = {"from_attributes": True}


class SwitchWorkspaceIn(BaseModel):
    workspace_id: uuid.UUID


class SwitchWorkspaceOut(BaseModel):
    access_token: str
    workspace: WorkspaceOut
