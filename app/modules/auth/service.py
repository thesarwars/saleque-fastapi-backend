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
from app.core.name_utils import compose_full_name, split_full_name
from app.core.redis import get_redis
from app.core.security import (
    DUMMY_PASSWORD_HASH,
    AccessClaims,
    create_access_token,
    generate_opaque_token,
    hash_password,
    hash_token,
    new_jti,
    sign_oauth_state,
    verify_oauth_state,
    verify_password,
)
from app.db.rls import apply_session_rls, set_rls_bypass, set_tenant_context
from app.db.uuid import generate_uuid7
from app.integrations.google_oauth import GoogleTokenResponse, get_google_oauth_client
from app.integrations.token_crypto import TokenCrypto, get_token_crypto
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.events import (
    AUTH_EMAIL_VERIFIED,
    AUTH_LOGIN,
    AUTH_LOGIN_LOCKED,
    AUTH_LOGOUT,
    AUTH_OAUTH_LINK,
    AUTH_PASSWORD_RESET,
    AUTH_SIGNUP,
    AUTH_TOKEN_REUSE,
)
from app.modules.auth.models import OAuthAccount, User, UserSession
from app.modules.auth.profile import build_user_profile
from app.modules.auth.redis_keys import (
    FORGOT_EMAIL_MAX_PER_HOUR,
    FORGOT_IP_MAX_PER_HOUR,
    FORGOT_RATE_TTL_SECONDS,
    LOGIN_FAIL_EMAIL_TTL_SECONDS,
    LOGIN_FAIL_IP_TTL_SECONDS,
    LOGIN_FAIL_MAX_ATTEMPTS,
    LOGIN_LOCK_TTL_SECONDS,
    OAUTH_STATE_TTL_SECONDS,
    RESEND_VERIFY_MAX_PER_HOUR,
    RESEND_VERIFY_RATE_TTL_SECONDS,
    RESET_TOKEN_TTL_SECONDS,
    VERIFY_TOKEN_TTL_SECONDS,
    forgot_email_rate_key,
    forgot_ip_rate_key,
    login_fail_email_key,
    login_fail_ip_key,
    login_lock_email_key,
    oauth_state_key,
    resend_verify_rate_key,
    reset_token_key,
    verify_token_key,
)
from app.modules.auth.repository import OAuthAccountRepository, SessionRepository, UserRepository
from app.modules.auth.schemas import (
    ChangePasswordOut,
    ForgotPasswordIn,
    LoginIn,
    LoginOut,
    OAuthStartOut,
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

GOOGLE_PROVIDER = "google"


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


@dataclass(frozen=True)
class VerifyEmailInternalResult:
    response: VerifyEmailOut
    session_id: uuid.UUID
    raw_refresh_token: str


@dataclass(frozen=True)
class OAuthCallbackInternalResult:
    access_token: str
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

    # ------------------------------------------------------------------
    # Notification accessors (called by notification worker via service surface)
    # ------------------------------------------------------------------

    async def complete_onboarding(
        self,
        user: "User",
        *,
        status: str,
        skipped_steps: list[str] | None,
        organization_id: uuid.UUID | None,
        ip_address: str | None = None,
    ) -> None:
        """Set onboarding status/skipped_steps and record an audit row.

        This is the single shared implementation used by both
        POST /api/internal/me/onboarding  (auth module)
        POST /api/internal/onboarding/complete  (onboarding module).

        Callers are responsible for flushing/committing the session.
        """
        user.onboarding_status = status
        user.onboarding_skipped_steps = skipped_steps or None
        await self._session.flush()
        await self.audit.record(
            action=f"onboarding.{status}",
            organization_id=organization_id,
            user_id=user.id,
            resource_type="user",
            resource_id=str(user.id),
            metadata={"skipped_steps": skipped_steps} if skipped_steps else None,
            ip_address=ip_address,
        )

    async def get_sms_opt_in(self, user_id: uuid.UUID) -> bool:
        """Return the sms_opt_in flag for a user (False if user not found)."""
        user = await self.users.get_by_id(user_id)
        if user is None:
            return False
        return user.sms_opt_in

    async def set_sms_opt_in(
        self,
        user_id: uuid.UUID,
        value: bool,
        *,
        ip_address: str | None = None,
    ) -> None:
        """Set the sms_opt_in flag for a user and write an audit record."""
        user = await self.users.get_by_id(user_id)
        if user is None:
            raise AppError("E_NOT_FOUND", "User not found", status_code=404)
        user.sms_opt_in = value
        await self._session.flush()
        action = "notification.sms_opt_in" if value else "notification.sms_opt_out"
        await self.audit.record(
            action=action,
            resource_type="user",
            resource_id=str(user.id),
            user_id=user.id,
            ip_address=ip_address,
        )

    async def get_user_email(self, user_id: uuid.UUID) -> str | None:
        """Return the email address for a user, or None if not found."""
        user = await self.users.get_by_id(user_id)
        if user is None:
            return None
        return user.email

    async def get_user_full_name(self, user_id: uuid.UUID) -> str | None:
        """Return the full_name for a user, or None if not found.

        Used by the report service for owner-dimension label resolution:
        owner_user_id (UUID) → human-readable display name.
        Mirrors the get_user_email pattern; delegates to UserRepository.
        """
        user = await self.users.get_by_id(user_id)
        if user is None:
            return None
        return user.full_name

    async def get_user_phone(self, user_id: uuid.UUID) -> str | None:
        """Return the E.164 phone for a user, or None if absent/not found."""
        user = await self.users.get_by_id(user_id)
        if user is None:
            return None
        return user.phone

    async def _apply_auth_bootstrap_rls(self) -> None:
        """Allow auth flows (signup/login) before tenant JWT context exists."""
        set_rls_bypass(True)
        await apply_session_rls(self._session)

    async def _apply_tenant_rls(
        self,
        *,
        user_id: uuid.UUID,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> None:
        set_tenant_context(
            user_id=user_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
        await apply_session_rls(self._session)

    async def signup(
        self,
        payload: SignupIn,
        *,
        ip_address: str | None = None,
    ) -> SignupInternalResult:
        await self._apply_auth_bootstrap_rls()
        email = normalize_email(payload.email)
        existing = await self.users.get_by_email_any(email)
        if existing is not None:
            if existing.deleted_at is not None:
                raise AppError(
                    "E_ACCOUNT_DELETED",
                    "An account with this email was deleted. Contact support to restore it.",
                    status_code=409,
                )
            raise AppError(
                "E_EMAIL_TAKEN",
                "An account with this email already exists",
                status_code=409,
            )

        phone: str | None = None
        raw_phone = (payload.phone or "").strip()
        # Treat bare country-code prefixes (e.g. "+880") as no phone provided
        digits_only = raw_phone.lstrip("+").replace(" ", "")
        if raw_phone and len(digits_only) >= 7:
            try:
                phone = validate_phone_e164(raw_phone)
            except ValueError as exc:
                raise AppError("E_VALIDATION", str(exc), status_code=422) from exc

        first_name = payload.first_name.strip()
        middle_name = payload.middle_name.strip() if payload.middle_name else None
        last_name = payload.last_name.strip()
        user = User(
            email=email,
            password_hash=hash_password(payload.password),
            first_name=first_name,
            middle_name=middle_name,
            last_name=last_name,
            full_name=compose_full_name(first_name, middle_name, last_name),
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
        await self._apply_auth_bootstrap_rls()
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
        await self._apply_tenant_rls(
            user_id=user.id,
            organization_id=context.organization_id,
            workspace_id=context.workspace_id,
        )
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
                user=build_user_profile(user),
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
        await self._apply_auth_bootstrap_rls()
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

    async def verify_email(
        self,
        token: str,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> VerifyEmailInternalResult:
        await self._apply_auth_bootstrap_rls()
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

        already_verified = user.email_verified_at is not None

        if not already_verified:
            now = datetime.now(UTC)
            user.email_verified_at = now
            if user.status == "pending_verification":
                user.status = "active"
            await self.audit.record(
                action=AUTH_EMAIL_VERIFIED,
                user_id=user.id,
                resource_type="user",
                resource_id=str(user.id),
                ip_address=ip_address,
            )

        await self._redis.delete(redis_key)
        await self._session.flush()

        context = await resolve_active_context(self._session, user)
        await self._apply_tenant_rls(
            user_id=user.id,
            organization_id=context.organization_id,
            workspace_id=context.workspace_id,
        )
        token_pair = await self._issue_token_pair(
            user,
            context,
            ip_address=ip_address,
            user_agent=user_agent,
        )

        return VerifyEmailInternalResult(
            response=VerifyEmailOut(
                verified=True,
                already_verified=already_verified,
                access_token=token_pair.access_token,
                user=build_user_profile(user),
            ),
            session_id=token_pair.session_id,
            raw_refresh_token=token_pair.raw_refresh_token,
        )

    async def forgot_password(
        self,
        email: EmailStr | str,
        *,
        ip_address: str | None = None,
    ) -> None:
        await self._apply_auth_bootstrap_rls()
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
        await self._apply_auth_bootstrap_rls()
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
        # Password reset proves email ownership — mark as verified if not already
        if user.email_verified_at is None:
            user.email_verified_at = now
        if user.status == "pending_verification":
            user.status = "active"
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

    async def change_password(
        self,
        user: User,
        *,
        current_password: str,
        new_password: str,
        ip_address: str | None = None,
    ) -> ChangePasswordOut:
        if user.password_hash is None:
            raise AppError(
                "E_NO_PASSWORD",
                "This account uses social login and has no password set",
                status_code=409,
            )
        if not verify_password(current_password, user.password_hash):
            raise AppError("E_INVALID_PASSWORD", "Current password is incorrect", status_code=403)

        user.password_hash = hash_password(new_password)
        await self._session.flush()

        await self.audit.record(
            action="auth.password_changed",
            user_id=user.id,
            resource_type="user",
            resource_id=str(user.id),
            ip_address=ip_address,
        )
        return ChangePasswordOut()

    async def delete_account(
        self,
        user: User,
        *,
        password: str | None = None,
        ip_address: str | None = None,
    ) -> None:
        """Soft-delete the account (spec users.md): hide, lock out, keep restorable."""
        # Password accounts must confirm with their current password
        if user.password_hash is not None:
            if not password or not verify_password(password, user.password_hash):
                raise AppError("E_INVALID_PASSWORD", "Current password is incorrect", status_code=403)

        from sqlalchemy import select

        from app.modules.organization.models import Membership, Organization

        # Orgs this user owns: block if any has other active members (ownership
        # must be transferred first); soft-delete the ones they alone occupy.
        owned = (
            await self._session.execute(
                select(Organization).where(
                    Organization.owner_user_id == user.id,
                    Organization.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        now = datetime.now(UTC)
        for org in owned:
            others = (
                await self._session.execute(
                    select(Membership.id).where(
                        Membership.organization_id == org.id,
                        Membership.user_id != user.id,
                        Membership.status == "active",
                    )
                )
            ).first()
            if others is not None:
                raise AppError(
                    "E_OWNER_TRANSFER_REQUIRED",
                    f'You own "{org.name}" which has other members. Transfer ownership before deleting your account.',
                    status_code=409,
                )
            org.deleted_at = now

        user.deleted_at = now
        await self.sessions.revoke_all_for_user(user.id, revoked_at=now)
        await self._session.flush()

        await self.audit.record(
            action="auth.account_deleted",
            user_id=user.id,
            resource_type="user",
            resource_id=str(user.id),
            metadata={"owned_orgs_soft_deleted": [str(o.id) for o in owned]} if owned else None,
            ip_address=ip_address,
        )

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

    async def oauth_start(self, provider: str) -> OAuthStartOut:
        if provider != GOOGLE_PROVIDER:
            raise AppError("E_VALIDATION", "Unsupported OAuth provider", status_code=422)

        state = sign_oauth_state(
            {"nonce": str(generate_uuid7()), "provider": GOOGLE_PROVIDER},
            secret=self._settings.jwt_secret,
        )
        await self._redis.set(
            oauth_state_key(hash_token(state)),
            "1",
            ex=OAUTH_STATE_TTL_SECONDS,
        )
        client = self._google_client()
        return OAuthStartOut(auth_url=client.build_authorization_url(state), state=state)

    async def oauth_callback(
        self,
        provider: str,
        *,
        code: str | None,
        state: str | None,
        error: str | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> OAuthCallbackInternalResult:
        if provider != GOOGLE_PROVIDER:
            raise AppError("E_VALIDATION", "Unsupported OAuth provider", status_code=422)

        if error:
            raise AppError("E_OAUTH_DENIED", "OAuth authorization was denied", status_code=403)

        if not code or not state:
            raise AppError("E_OAUTH_STATE_INVALID", "Invalid OAuth state", status_code=400)

        await self._consume_oauth_state(state, GOOGLE_PROVIDER)
        await self._apply_auth_bootstrap_rls()

        client = self._google_client()
        try:
            token_response = await client.exchange_code(code)
            profile = await client.fetch_userinfo(token_response.access_token)
        except ValueError as exc:
            raise AppError(
                "E_OAUTH_DENIED",
                "OAuth authentication failed",
                status_code=403,
            ) from exc

        if not profile.email_verified:
            raise AppError(
                "E_OAUTH_EMAIL_UNVERIFIED",
                "Google account email is not verified",
                status_code=403,
            )

        email = normalize_email(profile.email)
        user, is_new_user, is_email_link = await self._resolve_oauth_user(
            provider=GOOGLE_PROVIDER,
            provider_user_id=profile.sub,
            email=email,
            full_name=profile.name,
        )

        if user.status == "suspended":
            raise AppError("E_USER_SUSPENDED", "Account suspended", status_code=403)

        await self._upsert_oauth_account(
            user_id=user.id,
            provider=GOOGLE_PROVIDER,
            provider_user_id=profile.sub,
            token_response=token_response,
        )

        context = await resolve_active_context(self._session, user)
        await self._apply_tenant_rls(
            user_id=user.id,
            organization_id=context.organization_id,
            workspace_id=context.workspace_id,
        )
        token_pair = await self._issue_token_pair(
            user,
            context,
            ip_address=ip_address,
            user_agent=user_agent,
        )

        if is_email_link:
            await self.audit.record(
                action=AUTH_OAUTH_LINK,
                organization_id=context.organization_id,
                user_id=user.id,
                resource_type="oauth_account",
                resource_id=profile.sub,
                metadata={"provider": GOOGLE_PROVIDER},
                ip_address=ip_address,
            )
        elif is_new_user:
            await self.audit.record(
                action=AUTH_SIGNUP,
                organization_id=context.organization_id,
                user_id=user.id,
                resource_type="user",
                resource_id=str(user.id),
                metadata={"provider": GOOGLE_PROVIDER},
                ip_address=ip_address,
            )

        await self.audit.record(
            action=AUTH_LOGIN,
            organization_id=context.organization_id,
            user_id=user.id,
            resource_type="session",
            resource_id=str(token_pair.session_id),
            ip_address=ip_address,
        )

        return OAuthCallbackInternalResult(
            access_token=token_pair.access_token,
            session_id=token_pair.session_id,
            raw_refresh_token=token_pair.raw_refresh_token,
        )

    async def refresh(
        self,
        refresh_cookie: str,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> RefreshInternalResult:
        await self._apply_auth_bootstrap_rls()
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
        await self._apply_tenant_rls(
            user_id=user.id,
            organization_id=context.organization_id,
            workspace_id=context.workspace_id,
        )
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
            family_id=family_id or generate_uuid7(),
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

    def _google_client(self):
        return get_google_oauth_client(
            client_id=self._settings.google_oauth_client_id,
            client_secret=self._settings.google_oauth_client_secret,
            redirect_uri=self._settings.google_oauth_redirect_uri,
        )

    def _token_crypto(self) -> TokenCrypto:
        return get_token_crypto(self._settings.token_encryption_key)

    async def _consume_oauth_state(self, state: str, provider: str) -> None:
        try:
            payload = verify_oauth_state(state, secret=self._settings.jwt_secret)
        except ValueError as exc:
            raise AppError("E_OAUTH_STATE_INVALID", "Invalid OAuth state", status_code=400) from exc

        if payload.get("provider") != provider:
            raise AppError("E_OAUTH_STATE_INVALID", "Invalid OAuth state", status_code=400)

        key = oauth_state_key(hash_token(state))
        if not await self._redis.exists(key):
            raise AppError("E_OAUTH_STATE_INVALID", "Invalid OAuth state", status_code=400)
        await self._redis.delete(key)

    async def _resolve_oauth_user(
        self,
        *,
        provider: str,
        provider_user_id: str,
        email: str,
        full_name: str,
    ) -> tuple[User, bool, bool]:
        """Return (user, is_new_user, is_email_link)."""
        oauth_account = await self.oauth_accounts.get_by_provider_user(provider, provider_user_id)
        if oauth_account is not None:
            user = await self.users.get_by_id(oauth_account.user_id)
            if user is None:
                raise AppError("E_OAUTH_DENIED", "OAuth account is invalid", status_code=403)
            return user, False, False

        existing_by_email = await self.users.get_by_email(email)
        if existing_by_email is not None:
            other = await self.oauth_accounts.get_for_user_provider(existing_by_email.id, provider)
            if other is not None:
                raise AppError(
                    "E_EMAIL_TAKEN",
                    "This email is already linked to another sign-in method",
                    status_code=409,
                )
            return existing_by_email, False, True

        first_name, middle_name, last_name = split_full_name(full_name)
        user = User(
            email=email,
            password_hash=None,
            first_name=first_name,
            middle_name=middle_name,
            last_name=last_name,
            full_name=compose_full_name(first_name, middle_name, last_name),
            status="active",
            email_verified_at=datetime.now(UTC),
        )
        await self.users.create(user)
        bootstrap = await self.organizations.bootstrap_for_user(
            user.id,
            display_name=full_name,
            email=email,
        )
        user.last_active_workspace_id = bootstrap.workspace_id
        return user, True, False

    async def _upsert_oauth_account(
        self,
        *,
        user_id: uuid.UUID,
        provider: str,
        provider_user_id: str,
        token_response: GoogleTokenResponse,
    ) -> None:
        crypto = self._token_crypto()
        expires_at = None
        if token_response.expires_in:
            expires_at = datetime.now(UTC) + timedelta(seconds=int(token_response.expires_in))

        access_enc = crypto.encrypt(token_response.access_token)
        refresh_enc = (
            crypto.encrypt(token_response.refresh_token) if token_response.refresh_token else None
        )

        account = await self.oauth_accounts.get_by_provider_user(provider, provider_user_id)
        if account is None:
            await self.oauth_accounts.create(
                OAuthAccount(
                    user_id=user_id,
                    provider=provider,
                    provider_user_id=provider_user_id,
                    access_token_encrypted=access_enc,
                    refresh_token_encrypted=refresh_enc,
                    token_expires_at=expires_at,
                )
            )
            return

        account.access_token_encrypted = access_enc
        account.refresh_token_encrypted = refresh_enc
        account.token_expires_at = expires_at
        await self._session.flush()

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
