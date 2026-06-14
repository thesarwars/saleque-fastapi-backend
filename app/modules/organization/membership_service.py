from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.auth.models import User
from app.modules.invite.models import Invite
from app.modules.invite.repository import InviteRepository
from app.modules.organization.models import Membership
from app.modules.organization.repository import OrganizationRepository
from app.modules.organization.schemas import MemberListOut, MemberOut, PendingInviteOut, RoleOut
from app.modules.role.models import Role
from app.modules.role.repository import RoleRepository


class MembershipService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._org_repo = OrganizationRepository(session)
        self._invite_repo = InviteRepository(session)
        self._roles = RoleRepository(session)

    async def list_members(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> MemberListOut:
        memberships = await self._org_repo.list_memberships_for_workspace(
            organization_id, workspace_id
        )

        members: list[MemberOut] = []
        for m in memberships:
            user_result = await self._session.execute(
                select(User).where(User.id == m.user_id)
            )
            user = user_result.scalar_one_or_none()
            role = await self._roles.get_by_id(m.role_id)
            if user and role:
                members.append(
                    MemberOut(
                        membership_id=m.id,
                        user_id=m.user_id,
                        email=user.email,
                        full_name=user.full_name,
                        role_id=m.role_id,
                        role_name=role.name,
                        status=m.status,
                        joined_at=m.joined_at,
                    )
                )

        pending_invites = await self._invite_repo.list_pending_for_org(organization_id)
        invites: list[PendingInviteOut] = []
        for inv in pending_invites:
            # Org-wide invites (no workspace_id) show everywhere; workspace-scoped
            # invites only on their own workspace.
            if inv.workspace_id is not None and inv.workspace_id != workspace_id:
                continue
            role = await self._roles.get_by_id(inv.role_id)
            invites.append(
                PendingInviteOut(
                    invite_id=inv.id,
                    email=inv.email,
                    role_id=inv.role_id,
                    role_name=role.name if role else "member",
                    expires_at=inv.expires_at,
                    created_at=inv.created_at,
                )
            )

        return MemberListOut(members=members, invites=invites)

    async def list_assignable_roles(self, *, organization_id: uuid.UUID) -> list[RoleOut]:
        roles = await self._roles.list_assignable(organization_id)
        return [RoleOut.model_validate(r) for r in roles]

    async def change_role(
        self,
        *,
        membership_id: uuid.UUID,
        new_role_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID,
    ) -> Membership:
        membership = await self._org_repo.get_membership(membership_id)
        if membership is None or membership.organization_id != organization_id:
            raise AppError("E_NOT_FOUND", "Member not found", status_code=404)

        # Cannot change the org owner's role here
        org = await self._org_repo.get_organization(organization_id)
        if org and membership.user_id == org.owner_user_id:
            raise AppError(
                "E_FORBIDDEN",
                "Cannot change the organization owner's role",
                status_code=403,
            )

        new_role = await self._roles.get_by_id(new_role_id)
        if new_role is None:
            raise AppError("E_NOT_FOUND", "Role not found", status_code=404)

        old_role_id = membership.role_id
        membership.role_id = new_role_id
        await self._session.flush()
        from app.modules.audit_log.service import AuditLogService

        await AuditLogService(self._session).record(
            action="membership.role_changed",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="membership",
            resource_id=str(membership_id),
            metadata={
                "member_user_id": str(membership.user_id),
                "old_role_id": str(old_role_id),
                "new_role_id": str(new_role_id),
            },
        )
        return membership

    async def remove_member(
        self,
        *,
        membership_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID,
    ) -> None:
        membership = await self._org_repo.get_membership(membership_id)
        if membership is None or membership.organization_id != organization_id:
            raise AppError("E_NOT_FOUND", "Member not found", status_code=404)

        # Cannot remove the org owner
        org = await self._org_repo.get_organization(organization_id)
        if org and membership.user_id == org.owner_user_id:
            raise AppError(
                "E_FORBIDDEN",
                "Cannot remove the organization owner",
                status_code=403,
            )

        # Cannot remove if this is the last admin
        all_memberships = await self._org_repo.list_memberships_for_org(organization_id)
        admin_role = await self._roles.get_by_name("admin")
        owner_role = await self._roles.get_by_name("owner")
        admin_ids = {
            r.id for r in [admin_role, owner_role] if r is not None
        }
        remaining_admins = [
            m for m in all_memberships
            if m.role_id in admin_ids and m.id != membership_id
        ]
        if not remaining_admins:
            raise AppError(
                "E_FORBIDDEN",
                "Cannot remove the last admin from the organization",
                status_code=403,
            )

        removed_user_id = membership.user_id
        await self._session.delete(membership)
        await self._session.flush()
        from app.modules.audit_log.service import AuditLogService

        await AuditLogService(self._session).record(
            action="membership.removed",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="membership",
            resource_id=str(membership_id),
            metadata={"member_user_id": str(removed_user_id)},
        )
