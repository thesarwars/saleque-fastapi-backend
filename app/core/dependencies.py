"""FastAPI dependency providers shared across modules."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.redis import get_redis
from app.core.security import AccessClaims, decode_access_token
from app.db.rls import apply_session_rls, set_tenant_context
from app.db.session import get_db
from app.modules.auth.models import User
from app.modules.auth.repository import UserRepository

__all__ = [
    "get_client_ip",
    "get_current_user",
    "get_db",
    "get_optional_user",
    "get_redis_dep",
    "get_settings_dep",
    "get_user_agent",
]


async def get_settings_dep() -> Settings:
    return get_settings()


async def get_redis_dep():
    return get_redis()


def get_client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host
    return None


def get_user_agent(request: Request) -> str | None:
    return request.headers.get("User-Agent")


async def _resolve_user_from_bearer(
    authorization: str | None,
    session: AsyncSession,
    settings: Settings,
) -> User | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization[7:].strip()
    if not token:
        return None
    try:
        claims = decode_access_token(
            token,
            secret=settings.jwt_secret,
            algorithm=settings.jwt_algorithm,
        )
    except ValueError as exc:
        raise AppError("E_UNAUTHORIZED", "Invalid or expired token", status_code=401) from exc

    user = await UserRepository(session).get_by_id(uuid.UUID(claims.sub))
    if user is None:
        raise AppError("E_UNAUTHORIZED", "User not found", status_code=401)
    if user.status == "suspended":
        raise AppError("E_USER_SUSPENDED", "Account suspended", status_code=403)
    return user


async def get_optional_user(
    session: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
    authorization: Annotated[str | None, Header()] = None,
) -> User | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    try:
        return await _resolve_user_from_bearer(authorization, session, settings)
    except AppError:
        return None


async def get_current_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
    authorization: Annotated[str | None, Header()] = None,
) -> User:
    # Prefer the Authorization: Bearer header (used by all fetch() calls). Fall
    # back to the `accessToken` cookie so requests that can't set headers — e.g.
    # an <img src> thumbnail or an <a href> download of an attachment served by
    # the API (local-FS backend) — still authenticate. The cookie is SameSite=Lax,
    # so cross-site state-changing requests remain protected.
    token: str | None = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token:
        token = request.cookies.get("accessToken")
    if not token:
        raise AppError("E_UNAUTHORIZED", "Authentication required", status_code=401)
    try:
        claims = decode_access_token(
            token,
            secret=settings.jwt_secret,
            algorithm=settings.jwt_algorithm,
        )
    except ValueError as exc:
        raise AppError("E_UNAUTHORIZED", "Invalid or expired token", status_code=401) from exc

    user_id = uuid.UUID(claims.sub)
    org_id = uuid.UUID(claims.org_id)
    workspace_id = uuid.UUID(claims.workspace_id)
    set_tenant_context(user_id=user_id, organization_id=org_id, workspace_id=workspace_id)
    await apply_session_rls(session)

    user = await UserRepository(session).get_by_id(user_id)
    if user is None:
        raise AppError("E_UNAUTHORIZED", "User not found", status_code=401)
    if user.status == "suspended":
        raise AppError("E_USER_SUSPENDED", "Account suspended", status_code=403)

    request.state.access_claims = claims
    return user


async def get_access_claims(
    _user: Annotated[User, Depends(get_current_user)],
    request: Request,
) -> AccessClaims:
    claims = getattr(request.state, "access_claims", None)
    if claims is None:
        raise AppError("E_UNAUTHORIZED", "Authentication required", status_code=401)
    return claims
