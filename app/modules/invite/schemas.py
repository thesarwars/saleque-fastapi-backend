from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel, EmailStr, Field


class InviteCreateIn(BaseModel):
    email: EmailStr
    role_id: uuid.UUID
    workspace_id: uuid.UUID | None = None


class InviteOut(BaseModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID | None
    email: str
    role_id: uuid.UUID
    invited_by: uuid.UUID
    status: str
    expires_at: datetime.datetime
    created_at: datetime.datetime

    model_config = {"from_attributes": True}


class InvitePreviewOut(BaseModel):
    id: uuid.UUID
    email: str
    org_name: str
    workspace_name: str | None
    inviter_name: str
    role_name: str
    expires_at: datetime.datetime


class AcceptInviteOut(BaseModel):
    access_token: str
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
