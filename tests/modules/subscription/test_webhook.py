"""Tests for POST /webhooks/stripe — EPIC-15 (STORY-056, STORY-057), T7.

100% statement + branch coverage of ``app.modules.subscription.api.webhooks``
is a hard gate for this file — see the coordinator's coverage command in the
module docstring below the test inventory.

Approach
--------
- ``app.integrations.stripe.construct_event`` (the single Stripe mock seam)
  is monkeypatched to return a crafted event object (``SimpleNamespace``,
  mirrors ``tests/unit/modules/subscription/test_service.py``) — never real
  HMAC signature computation, except for the one test that proves a bad
  signature is rejected (that one lets the real seam raise).
- Redis is a tiny in-memory fake (``_FakeRedis``) supporting ``SET NX`` +
  ``DELETE`` semantics — deterministic, no live Redis dependency.
- The DB session is an ``AsyncMock`` produced by a fake ``async_session_factory``
  context manager; ``SubscriptionService`` / ``CreditService`` /
  ``OrganizationService`` / ``AuditLogService`` are patched at their defining
  modules (mirrors ``tests/unit/modules/subscription/test_service.py`` /
  ``tests/workers/test_trash_purge.py``) so no real DB or Stripe network call
  ever happens.

Test inventory
--------------
 1. test_bad_signature_returns_400
 2. test_bad_signature_value_error_returns_400
 3. test_subscription_created_plan_change_writes_audit
 4. test_subscription_paused_no_plan_change_no_audit
 5. test_subscription_resumed_no_plan_change_no_audit
 6. test_subscription_updated_cancel_at_period_end_no_plan_change
 7. test_subscription_deleted_downgrades_and_audits
 8. test_subscription_event_unknown_customer_skips_audit
 9. test_subscription_event_customer_as_object
10. test_invoice_paid_dispatches_invoice_handler
11. test_invoice_payment_failed_dispatches_invoice_handler
12. test_payment_method_attached_dispatches_handler
13. test_unknown_event_type_is_ignored_200
14. test_replayed_event_is_a_noop
15. test_handler_exception_releases_idempotency_key_and_500
16. test_checkout_session_completed_credit_pack_grants_credits (STORY-057)
17. test_checkout_session_completed_subscription_mode_ignored (STORY-057)
18. test_checkout_session_completed_non_credit_pack_kind_ignored (STORY-057)
19. test_checkout_session_completed_unknown_org_skips_grant (STORY-057)
20. test_checkout_session_completed_invalid_pack_skips_grant (STORY-057)
21. test_checkout_session_completed_resolves_org_via_customer_fallback (STORY-057)
"""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import stripe
from app.main import create_app
from httpx import ASGITransport, AsyncClient

_WEBHOOK_URL = "/webhooks/stripe"
_WEBHOOKS_MOD = "app.modules.subscription.api.webhooks"
_ORG_SVC = "app.modules.organization.service.OrganizationService"


# ---------------------------------------------------------------------------
# Fake Redis — deterministic SET NX / DELETE semantics, no live server.
# ---------------------------------------------------------------------------


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.deleted: list[str] = []

    async def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None
    ) -> bool | None:
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def delete(self, key: str) -> int:
        self.deleted.append(key)
        return 1 if self.store.pop(key, None) is not None else 0


# ---------------------------------------------------------------------------
# Fake DB session factory
# ---------------------------------------------------------------------------


def _fake_session_factory(session: AsyncMock) -> Any:
    @contextlib.asynccontextmanager
    async def _factory() -> Any:
        yield session

    return _factory


def _make_session() -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    return session


# ---------------------------------------------------------------------------
# Fake Stripe event builders (mirrors test_service.py's helpers)
# ---------------------------------------------------------------------------


def _fake_event(
    event_type: str, obj: SimpleNamespace, *, event_id: str = "evt_1"
) -> SimpleNamespace:
    return SimpleNamespace(id=event_id, type=event_type, data=SimpleNamespace(object=obj))


def _fake_subscription_object(*, sub_id: str = "sub_1", customer: Any = "cus_1") -> SimpleNamespace:
    return SimpleNamespace(id=sub_id, customer=customer)


def _fake_invoice_object(*, invoice_id: str = "in_1", customer: str = "cus_1") -> SimpleNamespace:
    return SimpleNamespace(id=invoice_id, customer=customer)


def _fake_payment_method_object(*, pm_id: str = "pm_1", customer: str = "cus_1") -> SimpleNamespace:
    return SimpleNamespace(id=pm_id, customer=customer)


def _fake_checkout_session_object(
    *,
    session_id: str = "cs_1",
    mode: str = "payment",
    customer: Any = "cus_1",
    metadata: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(id=session_id, mode=mode, customer=customer, metadata=metadata or {})


class FakeOrg:
    def __init__(self, *, id: uuid.UUID, plan_id: str = "free") -> None:
        self.id = id
        self.plan_id = plan_id


def _org_service_mock(org: FakeOrg | None) -> AsyncMock:
    instance = AsyncMock()
    instance.get_by_stripe_customer_id = AsyncMock(return_value=org)
    instance.get_organization = AsyncMock(return_value=org)
    return instance


def _make_app() -> Any:
    return create_app()


async def _post_webhook(app: Any, body: bytes = b"{}", *, raise_app_exceptions: bool = True) -> Any:
    transport = ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            _WEBHOOK_URL, content=body, headers={"stripe-signature": "t=1,v1=deadbeef"}
        )


# ===========================================================================
# 1-2. Bad signature -> 400
# ===========================================================================


@pytest.mark.asyncio
async def test_bad_signature_returns_400() -> None:
    app = _make_app()
    with patch(
        f"{_WEBHOOKS_MOD}.stripe_billing.construct_event",
        side_effect=stripe.SignatureVerificationError("bad sig", "sig_header"),
    ):
        response = await _post_webhook(app)
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_bad_signature_value_error_returns_400() -> None:
    app = _make_app()
    with patch(
        f"{_WEBHOOKS_MOD}.stripe_billing.construct_event",
        side_effect=ValueError("malformed payload"),
    ):
        response = await _post_webhook(app)
    assert response.status_code == 400


# ===========================================================================
# 3-9. customer.subscription.* dispatch + audit
# ===========================================================================


@pytest.mark.asyncio
async def test_subscription_created_plan_change_writes_audit() -> None:
    app = _make_app()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, plan_id="free")
    event = _fake_event(
        "customer.subscription.created", _fake_subscription_object(), event_id="evt_created"
    )
    session = _make_session()
    fake_redis = _FakeRedis()

    async def _apply(evt: Any) -> None:
        org.plan_id = "gold"  # simulate the real service's write-through

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
        patch(f"{_WEBHOOKS_MOD}.AuditLogService") as MockAuditSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(org)
        sub_instance = AsyncMock()
        sub_instance.apply_subscription_event = AsyncMock(side_effect=_apply)
        MockSubSvc.return_value = sub_instance
        audit_instance = AsyncMock()
        MockAuditSvc.return_value = audit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    assert response.json() == {"received": True}
    sub_instance.apply_subscription_event.assert_awaited_once_with(event)
    audit_instance.record.assert_awaited_once_with(
        action="billing.plan_changed",
        organization_id=org_id,
        user_id=None,
        resource_type="organization",
        resource_id=str(org_id),
        metadata={"from": "free", "to": "gold", "stripe_event_id": "evt_created"},
    )
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_subscription_paused_no_plan_change_no_audit() -> None:
    app = _make_app()
    org = FakeOrg(id=uuid.uuid7(), plan_id="gold")
    event = _fake_event(
        "customer.subscription.paused", _fake_subscription_object(), event_id="evt_paused"
    )
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
        patch(f"{_WEBHOOKS_MOD}.AuditLogService") as MockAuditSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(org)
        sub_instance = AsyncMock()
        MockSubSvc.return_value = sub_instance
        audit_instance = AsyncMock()
        MockAuditSvc.return_value = audit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    sub_instance.apply_subscription_event.assert_awaited_once_with(event)
    audit_instance.record.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_resumed_no_plan_change_no_audit() -> None:
    app = _make_app()
    org = FakeOrg(id=uuid.uuid7(), plan_id="gold")
    event = _fake_event(
        "customer.subscription.resumed", _fake_subscription_object(), event_id="evt_resumed"
    )
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
        patch(f"{_WEBHOOKS_MOD}.AuditLogService") as MockAuditSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(org)
        MockSubSvc.return_value = AsyncMock()
        audit_instance = AsyncMock()
        MockAuditSvc.return_value = audit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    audit_instance.record.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_updated_cancel_at_period_end_no_plan_change() -> None:
    app = _make_app()
    org = FakeOrg(id=uuid.uuid7(), plan_id="gold")
    event = _fake_event(
        "customer.subscription.updated", _fake_subscription_object(), event_id="evt_updated"
    )
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
        patch(f"{_WEBHOOKS_MOD}.AuditLogService") as MockAuditSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(org)
        MockSubSvc.return_value = AsyncMock()
        audit_instance = AsyncMock()
        MockAuditSvc.return_value = audit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    audit_instance.record.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_deleted_downgrades_and_audits() -> None:
    app = _make_app()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, plan_id="gold")
    event = _fake_event(
        "customer.subscription.deleted", _fake_subscription_object(), event_id="evt_deleted"
    )
    session = _make_session()
    fake_redis = _FakeRedis()

    async def _apply(evt: Any) -> None:
        org.plan_id = "free"

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
        patch(f"{_WEBHOOKS_MOD}.AuditLogService") as MockAuditSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(org)
        sub_instance = AsyncMock()
        sub_instance.apply_subscription_event = AsyncMock(side_effect=_apply)
        MockSubSvc.return_value = sub_instance
        audit_instance = AsyncMock()
        MockAuditSvc.return_value = audit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    audit_instance.record.assert_awaited_once_with(
        action="billing.plan_changed",
        organization_id=org_id,
        user_id=None,
        resource_type="organization",
        resource_id=str(org_id),
        metadata={"from": "gold", "to": "free", "stripe_event_id": "evt_deleted"},
    )


@pytest.mark.asyncio
async def test_subscription_event_unknown_customer_skips_audit() -> None:
    app = _make_app()
    event = _fake_event(
        "customer.subscription.updated",
        _fake_subscription_object(customer="cus_missing"),
        event_id="evt_unknown",
    )
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
        patch(f"{_WEBHOOKS_MOD}.AuditLogService") as MockAuditSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(None)
        sub_instance = AsyncMock()
        MockSubSvc.return_value = sub_instance
        audit_instance = AsyncMock()
        MockAuditSvc.return_value = audit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    sub_instance.apply_subscription_event.assert_awaited_once_with(event)
    audit_instance.record.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_event_customer_as_object() -> None:
    """Covers the non-string ``customer`` branch (an expanded Customer object)."""
    app = _make_app()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id, plan_id="gold")
    event = _fake_event(
        "customer.subscription.paused",
        _fake_subscription_object(customer=SimpleNamespace(id="cus_expanded")),
        event_id="evt_expanded",
    )
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
        patch(f"{_WEBHOOKS_MOD}.AuditLogService"),
    ):
        org_svc_instance = _org_service_mock(org)
        MockOrgSvc.return_value = org_svc_instance
        MockSubSvc.return_value = AsyncMock()

        response = await _post_webhook(app)

    assert response.status_code == 200
    org_svc_instance.get_by_stripe_customer_id.assert_awaited_once_with("cus_expanded")


# ===========================================================================
# 10-11. invoice.* dispatch
# ===========================================================================


@pytest.mark.asyncio
async def test_invoice_paid_dispatches_invoice_handler() -> None:
    app = _make_app()
    event = _fake_event("invoice.paid", _fake_invoice_object(), event_id="evt_invoice_paid")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
    ):
        sub_instance = AsyncMock()
        # apply_invoice_event now returns new notification ids (EPIC-11) —
        # empty here since this test only cares about the dispatch wiring.
        sub_instance.apply_invoice_event = AsyncMock(return_value=[])
        MockSubSvc.return_value = sub_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    sub_instance.apply_invoice_event.assert_awaited_once_with(event)


@pytest.mark.asyncio
async def test_invoice_payment_failed_dispatches_invoice_handler() -> None:
    app = _make_app()
    event = _fake_event(
        "invoice.payment_failed", _fake_invoice_object(), event_id="evt_invoice_failed"
    )
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
    ):
        sub_instance = AsyncMock()
        # apply_invoice_event now returns new notification ids (EPIC-11) —
        # empty here since this test only cares about the dispatch wiring.
        sub_instance.apply_invoice_event = AsyncMock(return_value=[])
        MockSubSvc.return_value = sub_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    sub_instance.apply_invoice_event.assert_awaited_once_with(event)


# ===========================================================================
# 12. payment_method.* dispatch
# ===========================================================================


@pytest.mark.asyncio
async def test_payment_method_attached_dispatches_handler() -> None:
    app = _make_app()
    event = _fake_event("payment_method.attached", _fake_payment_method_object(), event_id="evt_pm")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
    ):
        sub_instance = AsyncMock()
        MockSubSvc.return_value = sub_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    sub_instance.apply_payment_method_event.assert_awaited_once_with(event)


# ===========================================================================
# 16-21. checkout.session.completed dispatch (STORY-057, credit packs)
# ===========================================================================


@pytest.mark.asyncio
async def test_checkout_session_completed_credit_pack_grants_credits() -> None:
    app = _make_app()
    org_id = uuid.uuid7()
    org = FakeOrg(id=org_id)
    obj = _fake_checkout_session_object(
        session_id="cs_1",
        mode="payment",
        customer="cus_1",
        metadata={"kind": "credit_pack", "organization_id": str(org_id), "pack": "500"},
    )
    event = _fake_event("checkout.session.completed", obj, event_id="evt_checkout_1")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.CreditService") as MockCreditSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(org)
        credit_instance = AsyncMock()
        MockCreditSvc.return_value = credit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    credit_instance.grant_pack.assert_awaited_once_with(
        org, 500, invoice_id=None, reason="stripe_checkout_session:cs_1"
    )


@pytest.mark.asyncio
async def test_checkout_session_completed_subscription_mode_ignored() -> None:
    """A subscription-mode checkout session must never trigger a credit grant."""
    app = _make_app()
    obj = _fake_checkout_session_object(
        session_id="cs_2",
        mode="subscription",
        metadata={"kind": "credit_pack", "pack": "500"},
    )
    event = _fake_event("checkout.session.completed", obj, event_id="evt_checkout_2")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(f"{_WEBHOOKS_MOD}.CreditService") as MockCreditSvc,
    ):
        credit_instance = AsyncMock()
        MockCreditSvc.return_value = credit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    credit_instance.grant_pack.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkout_session_completed_non_credit_pack_kind_ignored() -> None:
    """A payment-mode session without ``metadata.kind == "credit_pack"`` is ignored."""
    app = _make_app()
    obj = _fake_checkout_session_object(session_id="cs_3", mode="payment", metadata={})
    event = _fake_event("checkout.session.completed", obj, event_id="evt_checkout_3")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(f"{_WEBHOOKS_MOD}.CreditService") as MockCreditSvc,
    ):
        credit_instance = AsyncMock()
        MockCreditSvc.return_value = credit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    credit_instance.grant_pack.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkout_session_completed_unknown_org_skips_grant() -> None:
    app = _make_app()
    obj = _fake_checkout_session_object(
        session_id="cs_4",
        mode="payment",
        customer="cus_missing",
        metadata={"kind": "credit_pack", "pack": "100"},
    )
    event = _fake_event("checkout.session.completed", obj, event_id="evt_checkout_4")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.CreditService") as MockCreditSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(None)
        credit_instance = AsyncMock()
        MockCreditSvc.return_value = credit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    credit_instance.grant_pack.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkout_session_completed_invalid_pack_skips_grant() -> None:
    app = _make_app()
    org = FakeOrg(id=uuid.uuid7())
    obj = _fake_checkout_session_object(
        session_id="cs_5",
        mode="payment",
        metadata={"kind": "credit_pack", "organization_id": str(org.id), "pack": "250"},
    )
    event = _fake_event("checkout.session.completed", obj, event_id="evt_checkout_5")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.CreditService") as MockCreditSvc,
    ):
        MockOrgSvc.return_value = _org_service_mock(org)
        credit_instance = AsyncMock()
        MockCreditSvc.return_value = credit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    credit_instance.grant_pack.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkout_session_completed_resolves_org_via_customer_fallback() -> None:
    """No ``metadata.organization_id`` -> falls back to the session's customer id."""
    app = _make_app()
    org = FakeOrg(id=uuid.uuid7())
    obj = _fake_checkout_session_object(
        session_id="cs_6",
        mode="payment",
        customer="cus_fallback",
        metadata={"kind": "credit_pack", "pack": "1000"},
    )
    event = _fake_event("checkout.session.completed", obj, event_id="evt_checkout_6")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(_ORG_SVC) as MockOrgSvc,
        patch(f"{_WEBHOOKS_MOD}.CreditService") as MockCreditSvc,
    ):
        org_svc_instance = _org_service_mock(org)
        MockOrgSvc.return_value = org_svc_instance
        credit_instance = AsyncMock()
        MockCreditSvc.return_value = credit_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    org_svc_instance.get_by_stripe_customer_id.assert_awaited_once_with("cus_fallback")
    credit_instance.grant_pack.assert_awaited_once_with(
        org, 1000, invoice_id=None, reason="stripe_checkout_session:cs_6"
    )


# ===========================================================================
# 13. Unknown event type -> ignored, 200
# ===========================================================================


@pytest.mark.asyncio
async def test_unknown_event_type_is_ignored_200() -> None:
    app = _make_app()
    event = _fake_event(
        "customer.updated", SimpleNamespace(id="cus_1"), event_id="evt_unknown_type"
    )
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
    ):
        sub_instance = AsyncMock()
        MockSubSvc.return_value = sub_instance

        response = await _post_webhook(app)

    assert response.status_code == 200
    assert response.json() == {"received": True}
    sub_instance.apply_subscription_event.assert_not_awaited()
    sub_instance.apply_invoice_event.assert_not_awaited()
    sub_instance.apply_payment_method_event.assert_not_awaited()
    # Idempotency key remains claimed even for an ignored event type.
    assert fake_redis.store.get("stripe:webhook:evt_unknown_type") == "1"


# ===========================================================================
# 14. Replay -> second delivery is a no-op
# ===========================================================================


@pytest.mark.asyncio
async def test_replayed_event_is_a_noop() -> None:
    app = _make_app()
    event = _fake_event("invoice.paid", _fake_invoice_object(), event_id="evt_replay")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
    ):
        sub_instance = AsyncMock()
        sub_instance.apply_invoice_event = AsyncMock(return_value=[])
        MockSubSvc.return_value = sub_instance

        first = await _post_webhook(app)
        second = await _post_webhook(app)

    assert first.status_code == 200
    assert second.status_code == 200
    sub_instance.apply_invoice_event.assert_awaited_once_with(event)


# ===========================================================================
# 15. Handler exception -> idempotency key released, 500
# ===========================================================================


@pytest.mark.asyncio
async def test_handler_exception_releases_idempotency_key_and_500() -> None:
    app = _make_app()
    event = _fake_event("invoice.paid", _fake_invoice_object(), event_id="evt_boom")
    session = _make_session()
    fake_redis = _FakeRedis()

    with (
        patch(f"{_WEBHOOKS_MOD}.stripe_billing.construct_event", return_value=event),
        patch(f"{_WEBHOOKS_MOD}.get_redis", return_value=fake_redis),
        patch(f"{_WEBHOOKS_MOD}.async_session_factory", new=_fake_session_factory(session)),
        patch(f"{_WEBHOOKS_MOD}.SubscriptionService") as MockSubSvc,
    ):
        sub_instance = AsyncMock()
        sub_instance.apply_invoice_event = AsyncMock(side_effect=RuntimeError("boom"))
        MockSubSvc.return_value = sub_instance

        response = await _post_webhook(app, raise_app_exceptions=False)

    assert response.status_code == 500
    assert "stripe:webhook:evt_boom" in fake_redis.deleted
    assert "stripe:webhook:evt_boom" not in fake_redis.store
    session.commit.assert_not_awaited()
