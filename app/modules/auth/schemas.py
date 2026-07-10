"""Pydantic request/response schemas for auth endpoints (EPIC-01)."""

from __future__ import annotations

import datetime
import uuid
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.modules.auth.validation import validate_password_policy


class SignupIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    first_name: str = Field(min_length=1, max_length=255)
    last_name: str = Field(min_length=1, max_length=255)
    phone: str | None = None

    @field_validator("password")
    @classmethod
    def _password_policy(cls, v: str) -> str:
        return validate_password_policy(v)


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

    @field_validator("new_password")
    @classmethod
    def _password_policy(cls, v: str) -> str:
        return validate_password_policy(v)


class ResetPasswordOut(BaseModel):
    message: str = "Password has been reset successfully."


class ChangePasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _password_policy(cls, v: str) -> str:
        return validate_password_policy(v)


class ChangePasswordOut(BaseModel):
    message: str = "Password has been changed successfully."


class DeleteAccountIn(BaseModel):
    # Required for password accounts; OAuth-only accounts have no password to confirm
    password: str | None = Field(default=None, max_length=128)


class DeleteAccountOut(BaseModel):
    message: str = "Your account has been deleted."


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
    first_name: str
    last_name: str
    full_name: str
    status: str
    onboarding_status: str = "pending"

    model_config = {"from_attributes": True}

    @field_validator("onboarding_status", mode="before")
    @classmethod
    def _onboarding_default(cls, v: object) -> object:
        # Column default applies at flush; in-memory rows may carry None
        return v if v is not None else "pending"


class OnboardingUpdateIn(BaseModel):
    status: Literal["completed", "skipped"]
    skipped_steps: list[Literal["workspace", "team", "personalization"]] = []


class OnboardingUpdateOut(BaseModel):
    onboarding_status: str
    skipped_steps: list[str] = []


class SmsOptInOut(BaseModel):
    sms_opt_in: bool
