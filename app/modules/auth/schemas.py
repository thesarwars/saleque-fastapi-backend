"""Pydantic request/response schemas for auth endpoints (EPIC-01)."""

from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel, EmailStr, Field


class SignupIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=1, max_length=255)
    phone: str | None = None


class SignupOut(BaseModel):
    user_id: uuid.UUID
    org_id: uuid.UUID
    workspace_id: uuid.UUID
    access_token: str
    email_sent: bool


class ResendVerificationIn(BaseModel):
    email: EmailStr


class ResendVerificationOut(BaseModel):
    message: str = "If an account exists, a verification email has been sent."


class VerifyEmailIn(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class VerifyEmailOut(BaseModel):
    verified: bool = True
    already_verified: bool = False
    access_token: str
    user: UserOut


class ForgotPasswordIn(BaseModel):
    email: EmailStr


class ForgotPasswordOut(BaseModel):
    message: str = "If an account exists, a password reset email has been sent."


class ResetPasswordIn(BaseModel):
    token: str = Field(min_length=1, max_length=512)
    new_password: str = Field(min_length=8, max_length=128)


class ResetPasswordOut(BaseModel):
    message: str = "Password has been reset successfully."


class OAuthStartOut(BaseModel):
    auth_url: str
    state: str


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class OrganizationOut(BaseModel):
    id: uuid.UUID
    name: str
    slug: str

    model_config = {"from_attributes": True}


class WorkspaceOut(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    organization_id: uuid.UUID

    model_config = {"from_attributes": True}


class LoginOut(BaseModel):
    access_token: str
    user: UserOut
    organization: OrganizationOut
    workspace: WorkspaceOut
    verification_required: bool


class TokenPairOut(BaseModel):
    access_token: str


class RefreshOut(BaseModel):
    access_token: str


class SessionOut(BaseModel):
    id: uuid.UUID
    ip_address: str | None
    user_agent: str | None
    created_at: datetime.datetime
    expires_at: datetime.datetime
    is_current: bool

    model_config = {"from_attributes": True}


class SessionsOut(BaseModel):
    sessions: list[SessionOut]


class SignOutOthersOut(BaseModel):
    revoked_count: int


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    status: str

    model_config = {"from_attributes": True}
