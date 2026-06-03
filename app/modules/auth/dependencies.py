"""Auth module FastAPI dependencies."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_access_claims,
    get_current_user,
    get_db,
    get_redis_dep,
)
from app.modules.auth.service import AuthService

__all__ = [
    "get_access_claims",
    "get_auth_service",
    "get_current_user",
]


async def get_auth_service(
    session: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis_dep)],
) -> AuthService:
    return AuthService(session, redis=redis)
