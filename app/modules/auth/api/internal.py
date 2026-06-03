"""Internal auth API routes."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_client_ip, get_db
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.schemas import (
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
