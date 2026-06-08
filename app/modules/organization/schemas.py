from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel


class MemberOut(BaseModel):
    kind: str = "member"
    membership_id: uuid.UUID
    user_id: uuid.UUID
    email: str
    full_name: str
    role_id: uuid.UUID
    role_name: str
    status: str
    joined_at: datetime.datetime

    model_config = {"from_attributes": True}


class PendingInviteOut(BaseModel):
    kind: str = "invite"
    invite_id: uuid.UUID
    email: str
    role_id: uuid.UUID
    role_name: str
    expires_at: datetime.datetime
    created_at: datetime.datetime

    model_config = {"from_attributes": True}


class MemberListOut(BaseModel):
    members: list[MemberOut]
    invites: list[PendingInviteOut]


class RoleChangeIn(BaseModel):
    role_id: uuid.UUID


class RoleOut(BaseModel):
    id: uuid.UUID
    name: str
    display_name: str
    description: str | None = None

    model_config = {"from_attributes": True}
