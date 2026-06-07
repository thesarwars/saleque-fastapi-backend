"""Shared user profile projection for auth and profile APIs."""

from __future__ import annotations

from app.modules.auth.models import User
from app.modules.auth.schemas import UserOut


def build_user_profile(user: User) -> UserOut:
    """Map a User ORM row to the public profile shape (email, name, status, id)."""
    return UserOut.model_validate(user)
