"""Internal auth API routes."""

from __future__ import annotations

import logging
import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import AccessClaims
from app.core.cookies import (
    build_refresh_cookie_value,
    clear_refresh_cookie_kwargs,
    refresh_cookie_kwargs,
)
from app.core.dependencies import get_client_ip, get_db, get_user_agent
from app.core.exceptions import AppError
from app.core.dependencies import get_access_claims
from app.modules.auth.dependencies import (
    get_auth_service,
    get_current_session_id,
    get_current_user,
    get_refresh_cookie,
)
from app.modules.auth.models import User
from app.modules.auth.profile import build_user_profile
from app.core.permissions import get_permissions_for_roles
from app.modules.auth.schemas import (
    ChangePasswordIn,
    ChangePasswordOut,
    DeleteAccountIn,
    DeleteAccountOut,
    ForgotPasswordIn,
    ForgotPasswordOut,
    OnboardingUpdateIn,
    OnboardingUpdateOut,
    LoginIn,
    LoginOut,
    OAuthStartOut,
    RefreshOut,
    ResendVerificationIn,
    ResendVerificationOut,
    ResetPasswordIn,
    ResetPasswordOut,
    SessionsOut,
    SignOutOthersOut,
    SignupIn,
    SignupOut,
    SmsOptInOut,
    UserOut,
    VerifyEmailIn,
    VerifyEmailOut,
)
from app.modules.auth.service import AuthService
from app.workers.tasks.email import send_verification_email

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])


def _set_refresh_cookie(
    response: Response, *, session_id: uuid.UUID, raw_refresh_token: str
) -> None:
    settings = get_settings()
    max_age = settings.refresh_token_ttl_days * 24 * 60 * 60
    response.set_cookie(
        value=build_refresh_cookie_value(str(session_id), raw_refresh_token),
        **refresh_cookie_kwargs(max_age_seconds=max_age, secure=settings.cookie_secure),
    )


def _clear_refresh_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(**clear_refresh_cookie_kwargs(secure=settings.cookie_secure))


def _oauth_callback_redirect_url(
    *, access_token: str | None = None, error: str | None = None
) -> str:
    settings = get_settings()
    base = f"{settings.frontend_url.rstrip('/')}/oauth/google/callback"
    if error:
        return f"{base}?error={quote(error)}"
    return f"{base}?access_token={quote(access_token or '')}"


@router.post("/oauth/google/start", response_model=OAuthStartOut)
async def oauth_google_start(
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> OAuthStartOut:
    return await auth.oauth_start("google")


@router.get("/oauth/google/callback")
async def oauth_google_callback(
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
    user_agent: Annotated[str | None, Depends(get_user_agent)],
    code: Annotated[str | None, Query()] = None,
    state: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    try:
        result = await auth.oauth_callback(
            "google",
            code=code,
            state=state,
            error=error,
            ip_address=ip,
            user_agent=user_agent,
        )
        await session.commit()
    except AppError as exc:
        return RedirectResponse(
            _oauth_callback_redirect_url(error=exc.code),
            status_code=status.HTTP_302_FOUND,
        )

    redirect = RedirectResponse(
        _oauth_callback_redirect_url(access_token=result.access_token),
        status_code=status.HTTP_302_FOUND,
    )
    _set_refresh_cookie(
        redirect,
        session_id=result.session_id,
        raw_refresh_token=result.raw_refresh_token,
    )
    return redirect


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


@router.post("/verify-email", response_model=VerifyEmailOut)
async def verify_email(
    body: VerifyEmailIn,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
    user_agent: Annotated[str | None, Depends(get_user_agent)],
) -> VerifyEmailOut:
    result = await auth.verify_email(
        body.token,
        ip_address=ip,
        user_agent=user_agent,
    )
    await session.commit()
    _set_refresh_cookie(
        response,
        session_id=result.session_id,
        raw_refresh_token=result.raw_refresh_token,
    )
    return result.response


@router.get("/me", response_model=UserOut)
async def get_current_user_profile(
    user: Annotated[User, Depends(get_current_user)],
) -> UserOut:
    return build_user_profile(user)


@router.post("/me/delete", response_model=DeleteAccountOut)
async def delete_account(
    body: DeleteAccountIn,
    response: Response,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
) -> DeleteAccountOut:
    await auth.delete_account(user, password=body.password, ip_address=ip)
    await session.commit()
    _clear_refresh_cookie(response)
    return DeleteAccountOut()


@router.post("/me/onboarding", response_model=OnboardingUpdateOut)
async def update_onboarding(
    body: OnboardingUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> OnboardingUpdateOut:
    user.onboarding_status = body.status
    user.onboarding_skipped_steps = body.skipped_steps or None
    await session.flush()
    await auth.audit.record(
        action=f"onboarding.{body.status}",
        user_id=user.id,
        resource_type="user",
        resource_id=str(user.id),
        metadata={"skipped_steps": body.skipped_steps} if body.skipped_steps else None,
    )
    await session.commit()
    return OnboardingUpdateOut(
        onboarding_status=user.onboarding_status,
        skipped_steps=user.onboarding_skipped_steps or [],
    )


@router.post("/me/sms/opt-in", response_model=SmsOptInOut)
async def sms_opt_in(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
) -> SmsOptInOut:
    await auth.set_sms_opt_in(user.id, True, ip_address=ip)
    await session.commit()
    return SmsOptInOut(sms_opt_in=True)


@router.post("/me/sms/opt-out", response_model=SmsOptInOut)
async def sms_opt_out(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
) -> SmsOptInOut:
    await auth.set_sms_opt_in(user.id, False, ip_address=ip)
    await session.commit()
    return SmsOptInOut(sms_opt_in=False)


@router.get("/me/permissions", response_model=dict)
async def get_my_permissions(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
) -> dict:
    return {"permissions": get_permissions_for_roles(claims.roles)}


@router.post(
    "/password/forgot",
    response_model=ForgotPasswordOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def forgot_password(
    body: ForgotPasswordIn,
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
) -> ForgotPasswordOut:
    await auth.forgot_password_from_body(body, ip_address=ip)
    await session.commit()
    return ForgotPasswordOut()


@router.post("/password/reset", response_model=ResetPasswordOut)
async def reset_password(
    body: ResetPasswordIn,
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
) -> ResetPasswordOut:
    result = await auth.reset_password_from_body(body, ip_address=ip)
    await session.commit()
    return result


@router.post("/password/change", response_model=ChangePasswordOut)
async def change_password(
    body: ChangePasswordIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
) -> ChangePasswordOut:
    result = await auth.change_password(
        user,
        current_password=body.current_password,
        new_password=body.new_password,
        ip_address=ip,
    )
    await session.commit()
    return result


@router.post("/login", response_model=LoginOut)
async def login(
    body: LoginIn,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    ip: Annotated[str | None, Depends(get_client_ip)],
    user_agent: Annotated[str | None, Depends(get_user_agent)],
) -> LoginOut:
    result = await auth.login_from_body(body, ip_address=ip, user_agent=user_agent)
    await session.commit()
    _set_refresh_cookie(
        response,
        session_id=result.session_id,
        raw_refresh_token=result.raw_refresh_token,
    )
    return result.response


@router.post("/refresh", response_model=RefreshOut)
async def refresh_tokens(
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    refresh_cookie: Annotated[str | None, Depends(get_refresh_cookie)],
    ip: Annotated[str | None, Depends(get_client_ip)],
    user_agent: Annotated[str | None, Depends(get_user_agent)],
) -> RefreshOut:
    if not refresh_cookie:
        raise AppError("E_UNAUTHORIZED", "Refresh token required", status_code=401)

    result = await auth.refresh(refresh_cookie, ip_address=ip, user_agent=user_agent)
    await session.commit()
    _set_refresh_cookie(
        response,
        session_id=result.session_id,
        raw_refresh_token=result.raw_refresh_token,
    )
    return result.response


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    user: Annotated[User, Depends(get_current_user)],
    current_session_id: Annotated[uuid.UUID, Depends(get_current_session_id)],
    ip: Annotated[str | None, Depends(get_client_ip)],
) -> None:
    await auth.logout(user.id, current_session_id, ip_address=ip)
    await db.commit()
    _clear_refresh_cookie(response)


@router.get("/sessions", response_model=SessionsOut)
async def list_sessions(
    auth: Annotated[AuthService, Depends(get_auth_service)],
    user: Annotated[User, Depends(get_current_user)],
    current_session_id: Annotated[uuid.UUID, Depends(get_current_session_id)],
) -> SessionsOut:
    return await auth.list_sessions(user.id, current_session_id)


@router.post("/sessions/sign-out-others", response_model=SignOutOthersOut)
async def sign_out_other_sessions(
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
    user: Annotated[User, Depends(get_current_user)],
    current_session_id: Annotated[uuid.UUID, Depends(get_current_session_id)],
) -> SignOutOthersOut:
    result = await auth.sign_out_others(user.id, current_session_id)
    await session.commit()
    return result
