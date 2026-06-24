from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.security import (
    AccessClaims,
    create_access_token,
    generate_opaque_token,
    hash_token,
    new_jti,
)
from app.core.config import get_settings
from app.db.rls import apply_session_rls, set_rls_bypass
from app.modules.invite.models import Invite
from app.modules.invite.repository import InviteRepository
from app.modules.invite.schemas import InvitePreviewOut, AcceptInviteOut
from app.modules.organization.repository import OrganizationRepository
from app.modules.role.repository import RoleRepository
from app.modules.auth.repository import UserRepository

INVITE_TTL_DAYS = 7


@dataclass
class CreateInviteResult:
    invite: Invite
    raw_token: str


class InviteService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = InviteRepository(session)
        self._org_repo = OrganizationRepository(session)
        self._roles = RoleRepository(session)
        self._users = UserRepository(session)

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID | None,
        email: str,
        role_id: uuid.UUID,
        invited_by: uuid.UUID,
    ) -> CreateInviteResult:
        existing = await self._repo.get_pending_by_email_and_org(email, organization_id)
        if existing is not None:
            raise AppError(
                "E_INVITE_EXISTS",
                "An active invite for this email already exists in this organization",
                status_code=409,
            )

        raw_token = generate_opaque_token()
        token_hash = hash_token(raw_token)
        expires_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=INVITE_TTL_DAYS)

        invite = await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            email=email,
            role_id=role_id,
            token_hash=token_hash,
            invited_by=invited_by,
            expires_at=expires_at,
        )
        return CreateInviteResult(invite=invite, raw_token=raw_token)

    async def resend(self, invite_id: uuid.UUID) -> CreateInviteResult:
        invite = await self._repo.get_by_id(invite_id)
        if invite is None or invite.status != "pending":
            raise AppError("E_NOT_FOUND", "Invite not found or not pending", status_code=404)

        raw_token = generate_opaque_token()
        token_hash = hash_token(raw_token)
        expires_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=INVITE_TTL_DAYS)
        invite = await self._repo.update_token(invite, token_hash=token_hash, expires_at=expires_at)
        return CreateInviteResult(invite=invite, raw_token=raw_token)

    async def revoke(self, invite_id: uuid.UUID) -> None:
        invite = await self._repo.get_by_id(invite_id)
        if invite is None or invite.status != "pending":
            raise AppError("E_NOT_FOUND", "Invite not found or not pending", status_code=404)
        await self._repo.set_status(invite, "revoked")

    async def get_preview(self, raw_token: str) -> InvitePreviewOut:
        """Unauthenticated — returns invite preview for the accept page."""
        token_hash = hash_token(raw_token)

        # Bypass RLS since this endpoint is unauthenticated
        set_rls_bypass(True)
        await apply_session_rls(self._session)

        invite = await self._repo.get_by_token_hash(token_hash)
        if invite is None or invite.status != "pending":
            raise AppError("E_INVITE_INVALID", "Invite not found or already used", status_code=410)
        if invite.expires_at < datetime.datetime.now(datetime.UTC):
            await self._repo.set_status(invite, "expired")
            raise AppError("E_INVITE_EXPIRED", "Invite has expired", status_code=410)

        org = await self._org_repo.get_organization(invite.organization_id)
        inviter = await self._users.get_by_id(invite.invited_by)
        role = await self._roles.get_by_id(invite.role_id)
        workspace = None
        if invite.workspace_id:
            workspace = await self._org_repo.get_workspace(invite.workspace_id)

        return InvitePreviewOut(
            id=invite.id,
            email=invite.email,
            org_name=org.name if org else "Unknown",
            workspace_name=workspace.name if workspace else None,
            inviter_name=inviter.full_name if inviter else "Unknown",
            role_name=role.name if role else "member",
            expires_at=invite.expires_at,
        )

    async def accept(self, raw_token: str, *, user_id: uuid.UUID) -> AcceptInviteOut:
        """Authenticated — creates membership and marks invite accepted."""
        token_hash = hash_token(raw_token)

        set_rls_bypass(True)
        await apply_session_rls(self._session)

        invite = await self._repo.get_by_token_hash(token_hash)
        if invite is None or invite.status != "pending":
            raise AppError("E_INVITE_INVALID", "Invite not found or already used", status_code=410)
        if invite.expires_at < datetime.datetime.now(datetime.UTC):
            await self._repo.set_status(invite, "expired")
            raise AppError("E_INVITE_EXPIRED", "Invite has expired", status_code=410)

        user = await self._users.get_by_id(user_id)
        if user is None:
            raise AppError("E_UNAUTHORIZED", "User not found", status_code=401)

        if user.email.lower() != invite.email.lower():
            raise AppError(
                "E_INVITE_EMAIL_MISMATCH",
                "This invite was sent to a different email address",
                status_code=409,
            )

        # Accepting an invite proves email ownership — mark as verified
        if user.email_verified_at is None:
            user.email_verified_at = datetime.datetime.now(datetime.UTC)
        if user.status == "pending_verification":
            user.status = "active"
        # Invited users join an existing workspace — the first-run wizard doesn't apply
        if user.onboarding_status == "pending":
            user.onboarding_status = "completed"

        # Create org-level membership if not already a member
        existing_membership = await self._org_repo.get_membership_by_org(
            user_id, invite.organization_id
        )
        if existing_membership is None:
            existing_membership = await self._org_repo.create_membership(
                user_id=user_id,
                organization_id=invite.organization_id,
                role_id=invite.role_id,
            )

        # Create workspace_member row if invite is workspace-scoped
        if invite.workspace_id is not None:
            existing_wm = await self._org_repo.get_workspace_member(
                existing_membership.id, invite.workspace_id
            )
            if existing_wm is None:
                await self._org_repo.create_workspace_member(
                    membership_id=existing_membership.id,
                    workspace_id=invite.workspace_id,
                    role_id=invite.role_id,
                )

        workspace_id = invite.workspace_id or await self._resolve_default_workspace(
            invite.organization_id
        )
        user.last_active_workspace_id = workspace_id

        await self._repo.set_status(
            invite, "accepted", accepted_at=datetime.datetime.now(datetime.UTC)
        )

        role = await self._roles.get_by_id(existing_membership.role_id)
        settings = get_settings()
        access_token = create_access_token(
            AccessClaims(
                sub=str(user_id),
                org_id=str(invite.organization_id),
                workspace_id=str(workspace_id),
                roles=[role.name if role else "member"],
                jti=new_jti(),
            ),
            secret=settings.jwt_secret,
            algorithm=settings.jwt_algorithm,
            ttl_minutes=settings.access_token_ttl_minutes,
        )

        return AcceptInviteOut(
            access_token=access_token,
            organization_id=invite.organization_id,
            workspace_id=workspace_id,
        )

    async def count_pending(self, *, organization_id: uuid.UUID) -> int:
        """Return the count of pending invites for the organization.

        Used by GetStartedService (EPIC-16, STORY-060) to check whether the
        teammate-invited milestone is complete.  A non-zero count means at least
        one invite is pending (teammate invited but not yet accepted).
        Note: accepted or revoked invites are not counted; caller should combine
        with membership count if they need total invited-ever semantics.
        """
        return await self._repo.count_pending_for_org(organization_id)

    async def count_sent(self, *, organization_id: uuid.UUID) -> int:
        """Return the count of pending OR accepted invites for the organization.

        Used by GetStartedService (EPIC-16, STORY-060) to determine whether
        the teammate-invited milestone is complete.  Counts both pending and
        accepted invites so that the milestone stays complete once a teammate
        accepts and the invite status transitions from pending to accepted.
        Revoked and expired invites are excluded.
        """
        return await self._repo.count_sent_for_org(organization_id)

    async def _resolve_default_workspace(self, organization_id: uuid.UUID) -> uuid.UUID:
        workspaces = await self._org_repo.list_workspaces_for_org(organization_id)
        if not workspaces:
            raise AppError("E_NO_MEMBERSHIP", "No workspace available", status_code=500)
        default = next((w for w in workspaces if w.is_default), workspaces[0])
        return default.id
