"""AuthService — business logic for EPIC-01."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from pydantic import EmailStr
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.redis import get_redis
from app.core.security import (
    AccessClaims,
    create_access_token,
    generate_opaque_token,
    hash_password,
    hash_token,
    new_jti,
)
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.events import AUTH_SIGNUP
from app.modules.auth.models import User
from app.modules.auth.redis_keys import (
    RESEND_VERIFY_MAX_PER_HOUR,
    RESEND_VERIFY_RATE_TTL_SECONDS,
    VERIFY_TOKEN_TTL_SECONDS,
    resend_verify_rate_key,
    verify_token_key,
)
from app.modules.auth.repository import OAuthAccountRepository, SessionRepository, UserRepository
from app.modules.auth.schemas import SignupIn, SignupOut
from app.modules.auth.validation import normalize_email, validate_phone_e164
from app.modules.organization.service import OrganizationService


@dataclass(frozen=True)
class SignupInternalResult:
    response: SignupOut
    verification_token: str
    user_email: str
    user_id: uuid.UUID


class AuthService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        redis: Redis | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._session = session
        self._redis = redis or get_redis()
        self._settings = settings or get_settings()
        self.users = UserRepository(session)
        self.sessions = SessionRepository(session)
        self.oauth_accounts = OAuthAccountRepository(session)
        self.organizations = OrganizationService(session)
        self.audit = AuditLogService(session)

    async def signup(
        self,
        payload: SignupIn,
        *,
        ip_address: str | None = None,
    ) -> SignupInternalResult:
        email = normalize_email(payload.email)
        existing = await self.users.get_by_email(email)
        if existing is not None:
            raise AppError(
                "E_EMAIL_TAKEN",
                "An account with this email already exists",
                status_code=409,
            )

        phone: str | None = None
        if payload.phone:
            try:
                phone = validate_phone_e164(payload.phone)
            except ValueError as exc:
                raise AppError("E_VALIDATION", str(exc), status_code=422) from exc

        user = User(
            email=email,
            password_hash=hash_password(payload.password),
            full_name=payload.full_name.strip(),
            phone=phone,
            status="pending_verification",
        )
        await self.users.create(user)

        bootstrap = await self.organizations.bootstrap_for_user(
            user.id,
            display_name=user.full_name,
            email=email,
        )
        user.last_active_workspace_id = bootstrap.workspace_id

        access_token = create_access_token(
            AccessClaims(
                sub=str(user.id),
                org_id=str(bootstrap.organization_id),
                workspace_id=str(bootstrap.workspace_id),
                roles=["owner"],
                jti=new_jti(),
            ),
            secret=self._settings.jwt_secret,
            algorithm=self._settings.jwt_algorithm,
            ttl_minutes=self._settings.access_token_ttl_minutes,
        )

        raw_verify_token = generate_opaque_token()
        await self._store_verification_token(raw_verify_token, user.id)

        await self.audit.record(
            action=AUTH_SIGNUP,
            organization_id=bootstrap.organization_id,
            user_id=user.id,
            resource_type="user",
            resource_id=str(user.id),
            ip_address=ip_address,
        )

        return SignupInternalResult(
            response=SignupOut(
                user_id=user.id,
                org_id=bootstrap.organization_id,
                workspace_id=bootstrap.workspace_id,
                access_token=access_token,
                email_sent=False,
            ),
            verification_token=raw_verify_token,
            user_email=email,
            user_id=user.id,
        )

    async def resend_verification(self, email: EmailStr | str) -> None:
        normalized = normalize_email(email)
        await self._check_resend_rate_limit(normalized)

        user = await self.users.get_by_email(normalized)
        if user is None or user.email_verified_at is not None:
            return

        raw_token = generate_opaque_token()
        await self._store_verification_token(raw_token, user.id)

        from app.workers.tasks.email import send_verification_email

        send_verification_email.delay(
            str(user.id),
            raw_token,
            normalized,
            user.full_name,
        )

    async def _store_verification_token(self, raw_token: str, user_id: uuid.UUID) -> None:
        token_hash = hash_token(raw_token)
        await self._redis.set(
            verify_token_key(token_hash),
            str(user_id),
            ex=VERIFY_TOKEN_TTL_SECONDS,
        )

    async def _check_resend_rate_limit(self, email: str) -> None:
        key = resend_verify_rate_key(hash_token(email))
        count = await self._redis.incr(key)
        if count == 1:
            await self._redis.expire(key, RESEND_VERIFY_RATE_TTL_SECONDS)
        if count > RESEND_VERIFY_MAX_PER_HOUR:
            ttl = await self._redis.ttl(key)
            retry_after = ttl if ttl and ttl > 0 else RESEND_VERIFY_RATE_TTL_SECONDS
            raise AppError(
                "E_RATE_LIMITED",
                "Too many verification emails requested. Try again later.",
                status_code=429,
                retry_after=retry_after,
            )
