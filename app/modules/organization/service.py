from __future__ import annotations

import logging
import re
import secrets
import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.organization.models import Organization, Workspace
from app.modules.organization.repository import OrganizationRepository
from app.modules.role.repository import RoleRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BootstrapResult:
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    membership_id: uuid.UUID


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "org"


class OrganizationService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = OrganizationRepository(session)
        self._roles = RoleRepository(session)

    async def create_for_user(
        self,
        user_id: uuid.UUID,
        *,
        name: str,
    ) -> BootstrapResult:
        """Create a new organization with a default workspace; creator becomes owner."""
        owner_role = await self._roles.get_by_name("owner")
        if owner_role is None:
            raise AppError(
                "E_ROLE_NOT_SEEDED",
                "Built-in roles are not seeded",
                status_code=500,
            )
        org_slug = f"{_slugify(name)}-{secrets.token_hex(4)}"
        org = await self._repo.create_organization(
            name=name,
            slug=org_slug,
            owner_user_id=user_id,
        )
        workspace = await self._repo.create_workspace(
            organization_id=org.id,
            name=name,
            slug=_slugify(name),
            is_default=True,
        )
        membership = await self._repo.create_membership(
            user_id=user_id,
            organization_id=org.id,
            role_id=owner_role.id,
        )
        from app.modules.pipeline.service import PipelineService

        await PipelineService.seed_defaults(
            self._session,
            organization_id=org.id,
            workspace_id=workspace.id,
        )
        from app.modules.audit_log.service import AuditLogService

        await AuditLogService(self._session).record(
            action="organization.created",
            organization_id=org.id,
            user_id=user_id,
            resource_type="organization",
            resource_id=str(org.id),
            metadata={"name": name},
        )
        await self._provision_stripe_customer(org, user_id=user_id)
        return BootstrapResult(
            organization_id=org.id,
            workspace_id=workspace.id,
            membership_id=membership.id,
        )

    async def bootstrap_for_user(
        self,
        user_id: uuid.UUID,
        *,
        display_name: str,
        email: str,
    ) -> BootstrapResult:
        # Idempotent: no-op if the user already has a membership
        existing = await self._repo.get_first_membership(user_id)
        if existing is not None:
            ws_list = await self._repo.list_workspaces_for_org(existing.organization_id)
            workspace_id = ws_list[0].id if ws_list else existing.organization_id
            return BootstrapResult(
                organization_id=existing.organization_id,
                workspace_id=workspace_id,
                membership_id=existing.id,
            )

        owner_role = await self._roles.get_by_name("owner")
        if owner_role is None:
            raise AppError(
                "E_ROLE_NOT_SEEDED",
                "Built-in roles are not seeded",
                status_code=500,
            )

        base_slug = _slugify(display_name or email.split("@")[0])
        org_slug = f"{base_slug}-{str(user_id)[:8]}"
        org = await self._repo.create_organization(
            name=display_name or email.split("@")[0],
            slug=org_slug,
            owner_user_id=user_id,
        )
        ws_name = display_name or email.split("@")[0]
        ws_slug = _slugify(ws_name)
        workspace = await self._repo.create_workspace(
            organization_id=org.id,
            name=ws_name,
            slug=ws_slug,
            is_default=True,
        )
        membership = await self._repo.create_membership(
            user_id=user_id,
            organization_id=org.id,
            role_id=owner_role.id,
        )
        from app.modules.pipeline.service import PipelineService

        await PipelineService.seed_defaults(
            self._session,
            organization_id=org.id,
            workspace_id=workspace.id,
        )
        await self._provision_stripe_customer(org, user_id=user_id)
        return BootstrapResult(
            organization_id=org.id,
            workspace_id=workspace.id,
            membership_id=membership.id,
        )

    async def _provision_stripe_customer(self, org: Organization, *, user_id: uuid.UUID) -> None:
        """Eagerly create the org's Stripe customer (ADR-0009 rule 1).

        Fail-open: org creation must succeed even when Stripe is unreachable,
        so any failure here is caught, logged with a stable event name, and
        recorded as an audit row — it never propagates to the caller.
        ``stripe_customer_id`` simply stays NULL on failure; a later billing
        action (checkout/portal) provisions it lazily via
        ``SubscriptionService.ensure_stripe_customer``.
        """
        from app.modules.audit_log.service import AuditLogService

        try:
            from app.modules.subscription.service import SubscriptionService

            customer_id = await SubscriptionService(self._session).ensure_stripe_customer(org)
        except Exception:
            logger.warning("billing.customer_provision_failed org_id=%s", org.id)
            await AuditLogService(self._session).record(
                action="billing.customer_provision_failed",
                organization_id=org.id,
                user_id=user_id,
                resource_type="organization",
                resource_id=str(org.id),
            )
            return

        await AuditLogService(self._session).record(
            action="billing.customer_provisioned",
            organization_id=org.id,
            user_id=user_id,
            resource_type="organization",
            resource_id=str(org.id),
            metadata={"stripe_customer_id": customer_id},
        )

    # ── billing (subscription module boundary) ──────────────────────────
    # The ONLY path subscription-module code may use to read/write
    # organization state — see app/modules/subscription/service.py.

    async def get_organization(self, org_id: uuid.UUID) -> Organization | None:
        return await self._repo.get_organization(org_id)

    async def get_by_stripe_customer_id(self, customer_id: str) -> Organization | None:
        return await self._repo.get_organization_by_stripe_customer_id(customer_id)

    async def list_workspaces_for_org(self, organization_id: uuid.UUID) -> list[Workspace]:
        """Return the org's non-deleted workspaces (used to scope org-level events).

        Billing is an organization-level concern (no ``workspace_id`` on
        ``subscriptions``/``invoices``), but ``notifications`` rows are
        workspace-scoped (NOT NULL). Callers needing to notify about an
        org-wide event (e.g. billing.payment_failed) resolve a workspace via
        this accessor rather than importing ``Workspace`` directly.
        """
        return await self._repo.list_workspaces_for_org(organization_id)

    async def set_stripe_customer_id(self, org_id: uuid.UUID, customer_id: str) -> None:
        await self._repo.set_stripe_customer_id(org_id, customer_id)

    async def set_plan_id(self, org_id: uuid.UUID, plan_id: str) -> None:
        await self._repo.set_plan_id(org_id, plan_id)

    # ── inbound mail attribution (mailbox module boundary) ───────────────
    # The ONLY path mailbox-module code may use to resolve a user's default
    # org/workspace — see app/modules/mailbox/service.py (STORY-081).

    async def resolve_default_context(self, user_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
        """Resolve the (organization_id, workspace_id) a user-global record with
        no org/workspace of its own (e.g. an inbound mail sync) should attribute
        to: the user's first ACTIVE membership ordered by ``joined_at``, then
        that organization's ``is_default`` workspace, else its first workspace.

        Mirrors ``resolve_active_context``'s/``InviteService._resolve_default_workspace``'s
        "is_default, else first" rule but is intentionally independent of both
        (neither takes a bare ``user_id`` with no request context) — see
        STORY-081 technical notes.
        """
        membership = await self._repo.get_first_membership(user_id)
        if membership is None:
            raise AppError(
                "E_NO_MEMBERSHIP", "User has no workspace membership", status_code=500
            )
        workspaces = await self._repo.list_workspaces_for_org(membership.organization_id)
        if not workspaces:
            raise AppError("E_NO_MEMBERSHIP", "No workspace available", status_code=500)
        default = next((w for w in workspaces if w.is_default), workspaces[0])
        return membership.organization_id, default.id
