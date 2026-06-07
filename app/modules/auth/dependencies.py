"""Auth module FastAPI dependencies."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Cookie, Depends
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cookies import REFRESH_COOKIE_NAME, parse_refresh_cookie_value
from app.core.dependencies import (
    get_access_claims,
    get_current_user,
    get_db,
    get_redis_dep,
)
from app.core.exceptions import AppError
from app.modules.auth.service import AuthService

__all__ = [
    "get_access_claims",
    "get_auth_service",
    "get_current_session_id",
    "get_current_user",
    "get_refresh_cookie",
]


def get_refresh_cookie(
    refresh_cookie: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
) -> str | None:
    return refresh_cookie


async def get_current_session_id(
    refresh_cookie: str | None = Depends(get_refresh_cookie),
) -> uuid.UUID:
    if not refresh_cookie:
        raise AppError("E_UNAUTHORIZED", "Refresh session required", status_code=401)
    try:
        session_id_str, _ = parse_refresh_cookie_value(refresh_cookie)
        return uuid.UUID(session_id_str)
    except ValueError as exc:
        raise AppError("E_UNAUTHORIZED", "Invalid refresh session", status_code=401) from exc


async def get_auth_service(
    session: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis_dep)],
) -> AuthService:
    return AuthService(session, redis=redis)
