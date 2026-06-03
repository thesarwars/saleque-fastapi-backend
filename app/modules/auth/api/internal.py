"""Internal auth API routes."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.cookies import build_refresh_cookie_value, refresh_cookie_kwargs
from app.core.dependencies import get_client_ip, get_db, get_user_agent
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.schemas import (
    LoginIn,
    LoginOut,
    ResendVerificationIn,
    ResendVerificationOut,
    SignupIn,
    SignupOut,
)
from app.modules.auth.service import AuthService
from app.workers.tasks.email import send_verification_email

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])


@router.post("/signup", response_model=SignupOut, status_code=status.HTTP_201_CREATED)
async def signup(
    body: SignupIn,
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
) -> SignupOut:
    result = await auth.signup(body, ip_address=ip)
    await session.commit()

    email_sent = False
    try:
        send_verification_email.delay(
            str(result.user_id),
            result.verification_token,
            result.user_email,
            body.full_name,
        )
        email_sent = True
    except Exception:
        logger.exception("Failed to queue verification email for user %s", result.user_id)

    return result.response.model_copy(update={"email_sent": email_sent})


@router.post(
    "/verify-email/resend",
    response_model=ResendVerificationOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def resend_verification_email(
    body: ResendVerificationIn,
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> ResendVerificationOut:
    await auth.resend_verification(body.email)
    await session.commit()
    return ResendVerificationOut()


@router.post("/login", response_model=LoginOut)
async def login(
    body: LoginIn,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
    user_agent: Annotated[str | None, Depends(get_user_agent)],
) -> LoginOut:
    settings = get_settings()
    result = await auth.login_from_body(body, ip_address=ip, user_agent=user_agent)
    await session.commit()

    max_age = settings.refresh_token_ttl_days * 24 * 60 * 60
    cookie_kwargs = refresh_cookie_kwargs(
        max_age_seconds=max_age,
        secure=settings.cookie_secure,
    )
    response.set_cookie(
        value=build_refresh_cookie_value(str(result.session_id), result.raw_refresh_token),
        **cookie_kwargs,
    )
    return result.response
