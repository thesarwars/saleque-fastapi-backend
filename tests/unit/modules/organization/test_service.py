"""Unit tests for OrganizationService's eager Stripe-customer provisioning
hook — EPIC-15 (STORY-056), T5b.

Fail-open contract (ADR-0009 rule 1: "A Stripe Customer is created on
organization creation"): org creation MUST succeed even when Stripe / the
subscription module is unreachable — any failure is caught, logged with a
stable event name, and recorded as a ``billing.customer_provision_failed``
audit row; it never propagates to the caller and ``stripe_customer_id``
simply stays ``NULL``. The hook must NOT run on ``bootstrap_for_user``'s
idempotent early-return path (existing membership).

All DB / PipelineService / AuditLogService / SubscriptionService calls are
mocked — no real DB, no real Stripe (mirrors
``tests/unit/modules/organization/test_membership_service.py`` and
``tests/unit/modules/auth/test_service.py``).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.modules.organization.models import Organization
from app.modules.organization.service import OrganizationService
from app.modules.role.models import Role

_PIPELINE_SEED = "app.modules.pipeline.service.PipelineService.seed_defaults"
_AUDIT_SVC = "app.modules.audit_log.service.AuditLogService"
_SUB_SVC = "app.modules.subscription.service.SubscriptionService"


def _service() -> OrganizationService:
    svc = OrganizationService(AsyncMock())
    svc._repo = AsyncMock()
    svc._roles = AsyncMock()
    return svc


def _owner_role() -> Role:
    return Role(id=uuid.uuid7(), name="owner", display_name="Owner")


def _stub_org(org_id: uuid.UUID) -> Organization:
    org = Organization(name="Acme", slug="acme", owner_user_id=uuid.uuid7())
    org.id = org_id
    org.stripe_customer_id = None
    return org


def _wire_create_repo(
    svc: OrganizationService,
    *,
    org: Organization,
    ws_id: uuid.UUID,
    membership_id: uuid.UUID,
) -> None:
    svc._repo.create_organization = AsyncMock(return_value=org)
    svc._repo.create_workspace = AsyncMock(return_value=SimpleNamespace(id=ws_id))
    svc._repo.create_membership = AsyncMock(return_value=SimpleNamespace(id=membership_id))
    svc._roles.get_by_name = AsyncMock(return_value=_owner_role())


# ===========================================================================
# create_for_user
# ===========================================================================


@pytest.mark.asyncio
async def test_create_for_user_provisions_stripe_customer_once() -> None:
    svc = _service()
    org_id = uuid.uuid7()
    org = _stub_org(org_id)
    ws_id, membership_id, user_id = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    _wire_create_repo(svc, org=org, ws_id=ws_id, membership_id=membership_id)

    with (
        patch(_PIPELINE_SEED, new=AsyncMock()),
        patch(_AUDIT_SVC) as MockAuditSvc,
        patch(_SUB_SVC) as MockSubSvc,
    ):
        audit_instance = AsyncMock()
        MockAuditSvc.return_value = audit_instance
        sub_instance = AsyncMock()
        sub_instance.ensure_stripe_customer = AsyncMock(return_value="cus_123")
        MockSubSvc.return_value = sub_instance

        result = await svc.create_for_user(user_id, name="Acme")

    sub_instance.ensure_stripe_customer.assert_awaited_once_with(org)
    assert result.organization_id == org_id

    actions = [call.kwargs["action"] for call in audit_instance.record.await_args_list]
    assert actions == ["organization.created", "billing.customer_provisioned"]
    provisioned_call = audit_instance.record.await_args_list[1]
    assert provisioned_call.kwargs["organization_id"] == org_id
    assert provisioned_call.kwargs["metadata"] == {"stripe_customer_id": "cus_123"}


@pytest.mark.asyncio
async def test_create_for_user_succeeds_when_stripe_provisioning_fails() -> None:
    """Fail-open: org creation must succeed even if Stripe/the subscription
    module raises; the failure is only reflected in a logged warning + an
    audit row, never propagated to the caller."""
    svc = _service()
    org_id = uuid.uuid7()
    org = _stub_org(org_id)
    ws_id, membership_id, user_id = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    _wire_create_repo(svc, org=org, ws_id=ws_id, membership_id=membership_id)

    with (
        patch(_PIPELINE_SEED, new=AsyncMock()),
        patch(_AUDIT_SVC) as MockAuditSvc,
        patch(_SUB_SVC) as MockSubSvc,
    ):
        audit_instance = AsyncMock()
        MockAuditSvc.return_value = audit_instance
        sub_instance = AsyncMock()
        sub_instance.ensure_stripe_customer = AsyncMock(side_effect=RuntimeError("stripe down"))
        MockSubSvc.return_value = sub_instance

        result = await svc.create_for_user(user_id, name="Acme")  # must not raise

    assert result.organization_id == org_id
    actions = [call.kwargs["action"] for call in audit_instance.record.await_args_list]
    assert actions == ["organization.created", "billing.customer_provision_failed"]
    failed_call = audit_instance.record.await_args_list[1]
    assert failed_call.kwargs["organization_id"] == org_id
    # stripe_customer_id was never set on the org since the Stripe call raised.
    assert org.stripe_customer_id is None


# ===========================================================================
# bootstrap_for_user
# ===========================================================================


@pytest.mark.asyncio
async def test_bootstrap_for_user_new_org_provisions_stripe_customer_once() -> None:
    svc = _service()
    svc._repo.get_first_membership = AsyncMock(return_value=None)
    org_id = uuid.uuid7()
    org = _stub_org(org_id)
    ws_id, membership_id, user_id = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    _wire_create_repo(svc, org=org, ws_id=ws_id, membership_id=membership_id)

    with (
        patch(_PIPELINE_SEED, new=AsyncMock()),
        patch(_AUDIT_SVC) as MockAuditSvc,
        patch(_SUB_SVC) as MockSubSvc,
    ):
        MockAuditSvc.return_value = AsyncMock()
        sub_instance = AsyncMock()
        sub_instance.ensure_stripe_customer = AsyncMock(return_value="cus_456")
        MockSubSvc.return_value = sub_instance

        result = await svc.bootstrap_for_user(
            user_id, display_name="Jane", email="jane@example.com"
        )

    sub_instance.ensure_stripe_customer.assert_awaited_once_with(org)
    assert result.organization_id == org_id


@pytest.mark.asyncio
async def test_bootstrap_for_user_seeds_default_pipelines() -> None:
    """STORY-008: bootstrap_for_user must seed the default deal + task
    pipelines (with stages) for the workspace it creates, exactly like
    ``create_for_user`` does."""
    svc = _service()
    svc._repo.get_first_membership = AsyncMock(return_value=None)
    org_id = uuid.uuid7()
    org = _stub_org(org_id)
    ws_id, membership_id, user_id = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    _wire_create_repo(svc, org=org, ws_id=ws_id, membership_id=membership_id)

    with (
        patch(_PIPELINE_SEED, new=AsyncMock()) as mock_seed,
        patch(_AUDIT_SVC) as MockAuditSvc,
        patch(_SUB_SVC) as MockSubSvc,
    ):
        MockAuditSvc.return_value = AsyncMock()
        sub_instance = AsyncMock()
        sub_instance.ensure_stripe_customer = AsyncMock(return_value="cus_789")
        MockSubSvc.return_value = sub_instance

        await svc.bootstrap_for_user(user_id, display_name="Jane", email="jane@example.com")

    mock_seed.assert_awaited_once_with(
        svc._session,
        organization_id=org_id,
        workspace_id=ws_id,
    )


@pytest.mark.asyncio
async def test_bootstrap_for_user_early_return_does_not_provision_stripe_customer() -> None:
    """The idempotent no-op path (an existing membership) must NOT run the
    eager Stripe-provisioning hook."""
    svc = _service()
    existing_org_id = uuid.uuid7()
    existing_membership_id = uuid.uuid7()
    user_id = uuid.uuid7()
    svc._repo.get_first_membership = AsyncMock(
        return_value=SimpleNamespace(id=existing_membership_id, organization_id=existing_org_id)
    )
    svc._repo.list_workspaces_for_org = AsyncMock(return_value=[])

    with patch(_SUB_SVC) as MockSubSvc:
        result = await svc.bootstrap_for_user(
            user_id, display_name="Jane", email="jane@example.com"
        )

    MockSubSvc.assert_not_called()
    assert result.organization_id == existing_org_id
    assert result.membership_id == existing_membership_id
