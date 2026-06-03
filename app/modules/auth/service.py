"""AuthService — business logic for EPIC-01."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import EmailStr
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.cookies import parse_refresh_cookie_value
from app.core.exceptions import AppError
from app.core.redis import get_redis
from app.core.security import (
    DUMMY_PASSWORD_HASH,
    AccessClaims,
    create_access_token,
    generate_opaque_token,
    hash_password,
    hash_token,
    new_jti,
    verify_password,
)
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.events import (
    AUTH_EMAIL_VERIFIED,
    AUTH_LOGIN,
    AUTH_LOGIN_LOCKED,
    AUTH_LOGOUT,
    AUTH_PASSWORD_RESET,
    AUTH_SIGNUP,
    AUTH_TOKEN_REUSE,
)
from app.modules.auth.models import User, UserSession
from app.modules.auth.redis_keys import (
    FORGOT_EMAIL_MAX_PER_HOUR,
    FORGOT_IP_MAX_PER_HOUR,
    FORGOT_RATE_TTL_SECONDS,
    LOGIN_FAIL_EMAIL_TTL_SECONDS,
    LOGIN_FAIL_IP_TTL_SECONDS,
    LOGIN_FAIL_MAX_ATTEMPTS,
    LOGIN_LOCK_TTL_SECONDS,
    RESEND_VERIFY_MAX_PER_HOUR,
    RESEND_VERIFY_RATE_TTL_SECONDS,
    RESET_TOKEN_TTL_SECONDS,
    VERIFY_TOKEN_TTL_SECONDS,
    forgot_email_rate_key,
    forgot_ip_rate_key,
    login_fail_email_key,
    login_fail_ip_key,
    login_lock_email_key,
    resend_verify_rate_key,
    reset_token_key,
    verify_token_key,
)
from app.modules.auth.repository import OAuthAccountRepository, SessionRepository, UserRepository
from app.modules.auth.schemas import (
    ForgotPasswordIn,
    LoginIn,
    LoginOut,
    OrganizationOut,
    RefreshOut,
    ResetPasswordIn,
    ResetPasswordOut,
    SessionOut,
    SessionsOut,
    SignOutOthersOut,
    SignupIn,
    SignupOut,
    UserOut,
    VerifyEmailOut,
    WorkspaceOut,
)
from app.modules.auth.validation import normalize_email, validate_phone_e164
from app.modules.organization.context import ActiveContext, resolve_active_context
from app.modules.organization.service import OrganizationService


@dataclass(frozen=True)
class SignupInternalResult:
    response: SignupOut
    verification_token: str
    user_email: str
    user_id: uuid.UUID


@dataclass(frozen=True)
class LoginInternalResult:
    response: LoginOut
    session_id: uuid.UUID
    raw_refresh_token: str


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    session_id: uuid.UUID
    raw_refresh_token: str


@dataclass(frozen=True)
class RefreshInternalResult:
    response: RefreshOut
    session_id: uuid.UUID
    raw_refresh_token: str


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

    async def login(
        self,
        email: str,
        password: str,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> LoginInternalResult:
        normalized = normalize_email(email)
        await self._ensure_login_not_locked(normalized, ip_address)

        user = await self.users.get_by_email(normalized)
        password_valid = False
        if user is not None and user.password_hash is not None:
            password_valid = verify_password(password, user.password_hash)
        else:
            verify_password(password, DUMMY_PASSWORD_HASH)

        if user is None or not password_valid:
            locked = await self._record_login_failure(normalized, ip_address, user)
            if locked:
                raise AppError(
                    "E_LOGIN_LOCKED",
                    "Too many failed login attempts. Try again later.",
                    status_code=429,
                    retry_after=LOGIN_LOCK_TTL_SECONDS,
                )
            raise AppError("E_BAD_CREDENTIALS", "Invalid email or password", status_code=401)

        if user.status == "suspended":
            raise AppError("E_USER_SUSPENDED", "Account suspended", status_code=403)

        await self._clear_login_failures(normalized, ip_address)

        context = await resolve_active_context(self._session, user)
        token_pair = await self._issue_token_pair(
            user,
            context,
            ip_address=ip_address,
            user_agent=user_agent,
        )

        verification_required = (
            user.email_verified_at is None or user.status == "pending_verification"
        )

        await self.audit.record(
            action=AUTH_LOGIN,
            organization_id=context.organization_id,
            user_id=user.id,
            resource_type="session",
            resource_id=str(token_pair.session_id),
            ip_address=ip_address,
        )

        return LoginInternalResult(
            response=LoginOut(
                access_token=token_pair.access_token,
                user=UserOut.model_validate(user),
                organization=OrganizationOut(
                    id=context.organization_id,
                    name=context.organization_name,
                    slug=context.organization_slug,
                ),
                workspace=WorkspaceOut(
                    id=context.workspace_id,
                    name=context.workspace_name,
                    slug=context.workspace_slug,
                    organization_id=context.organization_id,
                ),
                verification_required=verification_required,
            ),
            session_id=token_pair.session_id,
            raw_refresh_token=token_pair.raw_refresh_token,
        )

    async def login_from_body(
        self,
        payload: LoginIn,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> LoginInternalResult:
        return await self.login(
            str(payload.email),
            payload.password,
            ip_address=ip_address,
            user_agent=user_agent,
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

    async def verify_email(self, token: str, *, ip_address: str | None = None) -> VerifyEmailOut:
        raw = token.strip()
        if not raw:
            raise AppError("E_VALIDATION", "Verification token is required", status_code=422)

        redis_key = verify_token_key(hash_token(raw))
        user_id_raw = await self._redis.get(redis_key)

        if user_id_raw is None:
            raise AppError(
                "E_TOKEN_EXPIRED",
                "Verification link has expired or is invalid",
                status_code=410,
            )

        try:
            user_id = uuid.UUID(user_id_raw)
        except ValueError as exc:
            await self._redis.delete(redis_key)
            raise AppError(
                "E_TOKEN_EXPIRED",
                "Verification link has expired or is invalid",
                status_code=410,
            ) from exc

        user = await self.users.get_by_id(user_id)
        if user is None:
            await self._redis.delete(redis_key)
            raise AppError(
                "E_TOKEN_EXPIRED",
                "Verification link has expired or is invalid",
                status_code=410,
            )

        if user.email_verified_at is not None:
            await self._redis.delete(redis_key)
            return VerifyEmailOut(verified=True, already_verified=True)

        now = datetime.now(UTC)
        user.email_verified_at = now
        if user.status == "pending_verification":
            user.status = "active"
        await self._redis.delete(redis_key)
        await self._session.flush()

        await self.audit.record(
            action=AUTH_EMAIL_VERIFIED,
            user_id=user.id,
            resource_type="user",
            resource_id=str(user.id),
            ip_address=ip_address,
        )

        return VerifyEmailOut(verified=True, already_verified=False)

    async def forgot_password(
        self,
        email: EmailStr | str,
        *,
        ip_address: str | None = None,
    ) -> None:
        normalized = normalize_email(email)
        await self._check_forgot_rate_limit(normalized, ip_address)

        user = await self.users.get_by_email(normalized)
        if user is None or user.password_hash is None:
            return

        raw_token = generate_opaque_token()
        await self._store_reset_token(raw_token, user.id)

        from app.workers.tasks.email import send_password_reset_email

        send_password_reset_email.delay(
            str(user.id),
            raw_token,
            normalized,
            user.full_name,
        )

    async def forgot_password_from_body(
        self,
        payload: ForgotPasswordIn,
        *,
        ip_address: str | None = None,
    ) -> None:
        await self.forgot_password(payload.email, ip_address=ip_address)

    async def reset_password(
        self,
        token: str,
        new_password: str,
        *,
        ip_address: str | None = None,
    ) -> ResetPasswordOut:
        raw = token.strip()
        if not raw:
            raise AppError("E_VALIDATION", "Reset token is required", status_code=422)

        redis_key = reset_token_key(hash_token(raw))
        user_id_raw = await self._redis.get(redis_key)
        if user_id_raw is None:
            raise AppError(
                "E_TOKEN_EXPIRED",
                "Password reset link has expired or is invalid",
                status_code=410,
            )

        try:
            user_id = uuid.UUID(user_id_raw)
        except ValueError as exc:
            await self._redis.delete(redis_key)
            raise AppError(
                "E_TOKEN_EXPIRED",
                "Password reset link has expired or is invalid",
                status_code=410,
            ) from exc

        user = await self.users.get_by_id(user_id)
        if user is None:
            await self._redis.delete(redis_key)
            raise AppError(
                "E_TOKEN_EXPIRED",
                "Password reset link has expired or is invalid",
                status_code=410,
            )

        await self._redis.delete(redis_key)

        user.password_hash = hash_password(new_password)
        now = datetime.now(UTC)
        await self.sessions.revoke_all_for_user(user.id, revoked_at=now)
        await self._clear_login_failures(normalize_email(user.email), ip_address)
        await self._session.flush()

        await self.audit.record(
            action=AUTH_PASSWORD_RESET,
            user_id=user.id,
            resource_type="user",
            resource_id=str(user.id),
            ip_address=ip_address,
        )

        return ResetPasswordOut()

    async def reset_password_from_body(
        self,
        payload: ResetPasswordIn,
        *,
        ip_address: str | None = None,
    ) -> ResetPasswordOut:
        return await self.reset_password(
            payload.token,
            payload.new_password,
            ip_address=ip_address,
        )

    async def refresh(
        self,
        refresh_cookie: str,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> RefreshInternalResult:
        try:
            session_id_str, raw_token = parse_refresh_cookie_value(refresh_cookie)
            session_id = uuid.UUID(session_id_str)
        except ValueError as exc:
            raise AppError("E_UNAUTHORIZED", "Invalid refresh token", status_code=401) from exc

        session_row = await self.sessions.get_by_id(session_id)
        now = datetime.now(UTC)

        if session_row is None:
            raise AppError("E_UNAUTHORIZED", "Invalid refresh token", status_code=401)

        if session_row.expires_at < now or session_row.revoked_at is not None:
            await self._revoke_family(session_row.family_id)
            raise AppError("E_UNAUTHORIZED", "Invalid refresh token", status_code=401)

        if session_row.refresh_token_hash != hash_token(raw_token):
            await self._revoke_family(session_row.family_id)
            await self.audit.record(
                action=AUTH_TOKEN_REUSE,
                user_id=session_row.user_id,
                resource_type="session_family",
                resource_id=str(session_row.family_id),
                ip_address=ip_address,
            )
            raise AppError("E_UNAUTHORIZED", "Invalid refresh token", status_code=401)

        user = await self.users.get_by_id(session_row.user_id)
        if user is None or user.status == "suspended":
            raise AppError("E_UNAUTHORIZED", "Invalid refresh token", status_code=401)

        await self.sessions.revoke(session_row.id, revoked_at=now)
        context = await resolve_active_context(self._session, user)
        token_pair = await self._issue_token_pair(
            user,
            context,
            family_id=session_row.family_id,
            ip_address=ip_address,
            user_agent=user_agent,
        )

        return RefreshInternalResult(
            response=RefreshOut(access_token=token_pair.access_token),
            session_id=token_pair.session_id,
            raw_refresh_token=token_pair.raw_refresh_token,
        )

    async def logout(
        self,
        user_id: uuid.UUID,
        session_id: uuid.UUID,
        *,
        ip_address: str | None = None,
    ) -> None:
        session_row = await self.sessions.get_by_id(session_id)
        now = datetime.now(UTC)
        if session_row is not None and session_row.user_id == user_id:
            await self.sessions.revoke(session_id, revoked_at=now)
            await self.audit.record(
                action=AUTH_LOGOUT,
                user_id=user_id,
                resource_type="session",
                resource_id=str(session_id),
                ip_address=ip_address,
            )

    async def list_sessions(self, user_id: uuid.UUID, current_session_id: uuid.UUID) -> SessionsOut:
        now = datetime.now(UTC)
        rows = await self.sessions.list_active_for_user(user_id, now=now)
        return SessionsOut(
            sessions=[
                SessionOut(
                    id=row.id,
                    ip_address=row.ip_address,
                    user_agent=row.user_agent,
                    created_at=row.created_at,
                    expires_at=row.expires_at,
                    is_current=row.id == current_session_id,
                )
                for row in rows
            ]
        )

    async def sign_out_others(
        self, user_id: uuid.UUID, current_session_id: uuid.UUID
    ) -> SignOutOthersOut:
        now = datetime.now(UTC)
        active = await self.sessions.list_active_for_user(user_id, now=now)
        revoke_count = sum(1 for row in active if row.id != current_session_id)
        if revoke_count:
            await self.sessions.revoke_all_for_user_except(
                user_id,
                current_session_id,
                revoked_at=now,
            )
        return SignOutOthersOut(revoked_count=revoke_count)

    async def _revoke_family(self, family_id: uuid.UUID) -> None:
        await self.sessions.revoke_family(family_id, revoked_at=datetime.now(UTC))

    async def _issue_token_pair(
        self,
        user: User,
        context: ActiveContext,
        *,
        ip_address: str | None,
        user_agent: str | None,
        family_id: uuid.UUID | None = None,
    ) -> TokenPair:
        session_row, raw_refresh = await self._create_session(
            user.id,
            family_id=family_id or uuid.uuid4(),
            ip_address=ip_address,
            user_agent=user_agent,
        )
        access_token = create_access_token(
            AccessClaims(
                sub=str(user.id),
                org_id=str(context.organization_id),
                workspace_id=str(context.workspace_id),
                roles=context.roles,
                jti=new_jti(),
            ),
            secret=self._settings.jwt_secret,
            algorithm=self._settings.jwt_algorithm,
            ttl_minutes=self._settings.access_token_ttl_minutes,
        )
        return TokenPair(
            access_token=access_token,
            session_id=session_row.id,
            raw_refresh_token=raw_refresh,
        )

    async def _create_session(
        self,
        user_id: uuid.UUID,
        *,
        family_id: uuid.UUID,
        ip_address: str | None,
        user_agent: str | None,
    ) -> tuple[UserSession, str]:
        raw_refresh = generate_opaque_token()
        expires_at = datetime.now(UTC) + timedelta(days=self._settings.refresh_token_ttl_days)
        session_row = UserSession(
            user_id=user_id,
            family_id=family_id,
            refresh_token_hash=hash_token(raw_refresh),
            ip_address=ip_address,
            user_agent=user_agent,
            expires_at=expires_at,
        )
        await self.sessions.create(session_row)
        return session_row, raw_refresh

    async def _ensure_login_not_locked(self, email: str, ip_address: str | None) -> None:
        email_key = login_lock_email_key(hash_token(email))
        if await self._redis.exists(email_key):
            ttl = await self._redis.ttl(email_key)
            retry_after = ttl if ttl and ttl > 0 else LOGIN_LOCK_TTL_SECONDS
            raise AppError(
                "E_LOGIN_LOCKED",
                "Too many failed login attempts. Try again later.",
                status_code=429,
                retry_after=retry_after,
            )
        if ip_address:
            ip_fails = await self._redis.get(login_fail_ip_key(ip_address))
            if ip_fails and int(ip_fails) >= LOGIN_FAIL_MAX_ATTEMPTS:
                raise AppError(
                    "E_LOGIN_LOCKED",
                    "Too many failed login attempts. Try again later.",
                    status_code=429,
                    retry_after=LOGIN_FAIL_IP_TTL_SECONDS,
                )

    async def _record_login_failure(
        self,
        email: str,
        ip_address: str | None,
        user: User | None,
    ) -> bool:
        email_hash = hash_token(email)
        email_key = login_fail_email_key(email_hash)
        email_fails = await self._redis.incr(email_key)
        if email_fails == 1:
            await self._redis.expire(email_key, LOGIN_FAIL_EMAIL_TTL_SECONDS)

        if ip_address:
            ip_key = login_fail_ip_key(ip_address)
            ip_fails = await self._redis.incr(ip_key)
            if ip_fails == 1:
                await self._redis.expire(ip_key, LOGIN_FAIL_IP_TTL_SECONDS)

        if email_fails >= LOGIN_FAIL_MAX_ATTEMPTS:
            lock_key = login_lock_email_key(email_hash)
            await self._redis.set(lock_key, "1", ex=LOGIN_LOCK_TTL_SECONDS)
            if user is not None:
                await self.audit.record(
                    action=AUTH_LOGIN_LOCKED,
                    user_id=user.id,
                    ip_address=ip_address,
                    metadata={"email_hash": email_hash},
                )
                from app.workers.tasks.email import send_login_lockout_email

                send_login_lockout_email.delay(str(user.id), email, user.full_name)
            return True
        return False

    async def _clear_login_failures(self, email: str, ip_address: str | None) -> None:
        await self._redis.delete(login_fail_email_key(hash_token(email)))
        if ip_address:
            await self._redis.delete(login_fail_ip_key(ip_address))

    async def _store_verification_token(self, raw_token: str, user_id: uuid.UUID) -> None:
        token_hash = hash_token(raw_token)
        await self._redis.set(
            verify_token_key(token_hash),
            str(user_id),
            ex=VERIFY_TOKEN_TTL_SECONDS,
        )

    async def _store_reset_token(self, raw_token: str, user_id: uuid.UUID) -> None:
        token_hash = hash_token(raw_token)
        await self._redis.set(
            reset_token_key(token_hash),
            str(user_id),
            ex=RESET_TOKEN_TTL_SECONDS,
        )

    async def _check_forgot_rate_limit(self, email: str, ip_address: str | None) -> None:
        if ip_address:
            ip_key = forgot_ip_rate_key(ip_address)
            ip_count = await self._redis.incr(ip_key)
            if ip_count == 1:
                await self._redis.expire(ip_key, FORGOT_RATE_TTL_SECONDS)
            if ip_count > FORGOT_IP_MAX_PER_HOUR:
                ttl = await self._redis.ttl(ip_key)
                retry_after = ttl if ttl and ttl > 0 else FORGOT_RATE_TTL_SECONDS
                raise AppError(
                    "E_RATE_LIMITED",
                    "Too many password reset requests. Try again later.",
                    status_code=429,
                    retry_after=retry_after,
                )

        email_key = forgot_email_rate_key(hash_token(email))
        email_count = await self._redis.incr(email_key)
        if email_count == 1:
            await self._redis.expire(email_key, FORGOT_RATE_TTL_SECONDS)
        if email_count > FORGOT_EMAIL_MAX_PER_HOUR:
            ttl = await self._redis.ttl(email_key)
            retry_after = ttl if ttl and ttl > 0 else FORGOT_RATE_TTL_SECONDS
            raise AppError(
                "E_RATE_LIMITED",
                "Too many password reset requests. Try again later.",
                status_code=429,
                retry_after=retry_after,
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
