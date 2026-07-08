"""Unit tests for the nightly Stripe reconciliation Celery task — EPIC-15
(STORY-056), T8.

All DB/session interactions are mocked — no real DB, no real Stripe network
calls (mirrors ``tests/workers/test_trash_purge.py``'s fully-mocked style).

Design under test
------------------
Phase 1 (enumeration) uses a raw-SQL session under RLS bypass to list every
organization's id/name/stripe_customer_id.

Phase 2, per organization:
  - ``stripe_customer_id is None`` -> backfill: ``SubscriptionService.
    ensure_stripe_customer`` runs for real (only ``OrganizationService`` and
    the Stripe seam are mocked), proving the Stripe customer id is actually
    persisted via ``OrganizationService.set_stripe_customer_id``.
  - otherwise -> reconcile: the local ``subscriptions`` mirror is compared
    against Stripe's authoritative state; on drift the local row is
    corrected via ``SubscriptionService.apply_subscription_event`` (a
    synthetic event) and a ``billing.drift_detected`` warning + audit row
    are emitted; no drift -> no corrective write, no alert.

Test inventory
---------------
- test_null_customer_org_is_backfilled_and_persisted
- test_reconcile_detects_and_corrects_drift
- test_reconcile_detects_plan_change_drift
- test_reconcile_no_drift_is_a_noop
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.config import get_settings

# ---------------------------------------------------------------------------
# Helpers — fake session / context-manager factories (mirrors test_trash_purge.py)
# ---------------------------------------------------------------------------


def _make_execute_result(rows: list[tuple]) -> MagicMock:
    result = MagicMock()
    result.fetchall.return_value = rows
    return result


def _make_session(execute_rows: list[tuple] | None = None) -> AsyncMock:
    session = AsyncMock()
    if execute_rows is not None:
        session.execute = AsyncMock(return_value=_make_execute_result(execute_rows))
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


def _make_cm(session: AsyncMock) -> AsyncMock:
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _routing_factory(*sessions: AsyncMock):
    """Return a ``worker_session_factory`` stand-in: Nth call -> Nth session's CM.

    The last session is reused for any call beyond the provided list (mirrors
    ``tests/workers/test_trash_purge.py``'s ``_routing_factory``).
    """
    cms = [_make_cm(s) for s in sessions]
    call_idx = {"n": 0}

    def _factory():
        idx = min(call_idx["n"], len(cms) - 1)
        call_idx["n"] += 1
        return cms[idx]

    return _factory


# ---------------------------------------------------------------------------
# 1. NULL stripe_customer_id -> backfilled + persisted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_null_customer_org_is_backfilled_and_persisted() -> None:
    org_id = uuid.uuid7()
    enumerate_session = _make_session(execute_rows=[(str(org_id), "Acme Inc", None)])
    backfill_session = _make_session()

    with (
        patch(
            "app.workers.tasks.billing.worker_session_factory",
            side_effect=_routing_factory(enumerate_session, backfill_session),
        ),
        patch("app.workers.tasks.billing.set_rls_bypass", return_value=object()),
        patch("app.workers.tasks.billing.reset_rls_context"),
        patch("app.workers.tasks.billing.apply_session_rls", new_callable=AsyncMock),
        patch("app.integrations.stripe.create_customer", return_value="cus_new") as mock_create,
        patch("app.modules.organization.service.OrganizationService") as MockOrgSvc,
    ):
        org_svc_instance = AsyncMock()
        MockOrgSvc.return_value = org_svc_instance

        from app.workers.tasks.billing import _reconcile_async

        result = await _reconcile_async()

    assert result["backfilled"] == 1
    assert result["reconciled"] == 0
    assert result["drift_detected"] == 0
    mock_create.assert_called_once_with(str(org_id), name="Acme Inc")
    org_svc_instance.set_stripe_customer_id.assert_awaited_once_with(org_id, "cus_new")


# ---------------------------------------------------------------------------
# 2. Drift detected -> corrected + alert (log + audit)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_detects_and_corrects_drift() -> None:
    org_id = uuid.uuid7()
    enumerate_session = _make_session(execute_rows=[(str(org_id), "Acme Inc", "cus_1")])
    reconcile_session = _make_session()

    local_sub = SimpleNamespace(
        stripe_subscription_id="sub_1", status="active", cancel_at_period_end=False
    )
    remote_sub = SimpleNamespace(status="past_due", cancel_at_period_end=False)

    with (
        patch(
            "app.workers.tasks.billing.worker_session_factory",
            side_effect=_routing_factory(enumerate_session, reconcile_session),
        ),
        patch("app.workers.tasks.billing.set_rls_bypass", return_value=object()),
        patch("app.workers.tasks.billing.reset_rls_context"),
        patch("app.workers.tasks.billing.apply_session_rls", new_callable=AsyncMock),
        patch(
            "app.modules.subscription.repository.SubscriptionRepository.get_by_org",
            AsyncMock(return_value=local_sub),
        ),
        patch(
            "app.integrations.stripe.retrieve_subscription", return_value=remote_sub
        ) as mock_retrieve,
        patch(
            "app.modules.subscription.service.SubscriptionService.apply_subscription_event",
            new_callable=AsyncMock,
        ) as mock_apply,
        patch(
            "app.modules.audit_log.service.AuditLogService.record",
            new_callable=AsyncMock,
        ) as mock_audit,
        # Spy on the module logger directly rather than via caplog: earlier
        # tests in the full suite (Starlette TestClient) reconfigure logging,
        # which makes caplog's capture order-dependent. A direct logger spy is
        # immune to that global-state pollution.
        patch("app.workers.tasks.billing.logger") as mock_logger,
    ):
        from app.workers.tasks.billing import _reconcile_async

        result = await _reconcile_async()

    assert result["reconciled"] == 1
    assert result["drift_detected"] == 1
    mock_retrieve.assert_called_once_with("sub_1")

    mock_apply.assert_awaited_once()
    synthetic_event = mock_apply.await_args.args[0]
    assert synthetic_event.type == "customer.subscription.updated"
    assert synthetic_event.data.object.id == "sub_1"

    mock_audit.assert_awaited_once()
    audit_kwargs = mock_audit.await_args.kwargs
    assert audit_kwargs["action"] == "billing.drift_detected"
    assert audit_kwargs["organization_id"] == org_id
    assert audit_kwargs["user_id"] is None
    assert audit_kwargs["metadata"]["status"] == {"local": "active", "remote": "past_due"}

    assert any(
        "billing.drift_detected" in str(call.args[0]) for call in mock_logger.warning.call_args_list
    )


# ---------------------------------------------------------------------------
# 3. Plan changed in Stripe, status unchanged -> drift detected + corrected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_detects_plan_change_drift() -> None:
    """A manual plan change in Stripe (silver -> gold) that leaves the status
    unchanged ('active' both sides) is still detected as drift and corrected.

    Reads the gold-monthly price id from the same settings singleton the
    worker's ``SubscriptionService`` uses, so the assertion holds regardless
    of any ``STRIPE_PRICE_*`` env override.
    """
    org_id = uuid.uuid7()
    enumerate_session = _make_session(execute_rows=[(str(org_id), "Acme Inc", "cus_1")])
    reconcile_session = _make_session()

    local_sub = SimpleNamespace(
        stripe_subscription_id="sub_1",
        status="active",
        cancel_at_period_end=False,
        plan_id="silver",
        cycle="monthly",
    )
    gold_monthly_price = get_settings().stripe_price_gold_monthly
    remote_sub = SimpleNamespace(
        status="active",
        cancel_at_period_end=False,
        items=SimpleNamespace(data=[SimpleNamespace(price=SimpleNamespace(id=gold_monthly_price))]),
    )

    with (
        patch(
            "app.workers.tasks.billing.worker_session_factory",
            side_effect=_routing_factory(enumerate_session, reconcile_session),
        ),
        patch("app.workers.tasks.billing.set_rls_bypass", return_value=object()),
        patch("app.workers.tasks.billing.reset_rls_context"),
        patch("app.workers.tasks.billing.apply_session_rls", new_callable=AsyncMock),
        patch(
            "app.modules.subscription.repository.SubscriptionRepository.get_by_org",
            AsyncMock(return_value=local_sub),
        ),
        patch("app.integrations.stripe.retrieve_subscription", return_value=remote_sub),
        patch(
            "app.modules.subscription.service.SubscriptionService.apply_subscription_event",
            new_callable=AsyncMock,
        ) as mock_apply,
        patch(
            "app.modules.audit_log.service.AuditLogService.record",
            new_callable=AsyncMock,
        ) as mock_audit,
        patch("app.workers.tasks.billing.logger"),
    ):
        from app.workers.tasks.billing import _reconcile_async

        result = await _reconcile_async()

    assert result["reconciled"] == 1
    assert result["drift_detected"] == 1

    mock_apply.assert_awaited_once()
    synthetic_event = mock_apply.await_args.args[0]
    assert synthetic_event.type == "customer.subscription.updated"
    assert synthetic_event.data.object.id == "sub_1"

    mock_audit.assert_awaited_once()
    audit_kwargs = mock_audit.await_args.kwargs
    assert audit_kwargs["action"] == "billing.drift_detected"
    assert audit_kwargs["metadata"]["plan"] == {
        "local": {"plan_id": "silver", "cycle": "monthly"},
        "remote": {"plan_id": "gold", "cycle": "monthly"},
    }


# ---------------------------------------------------------------------------
# 4. No drift -> no correction, no alert
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_no_drift_is_a_noop() -> None:
    org_id = uuid.uuid7()
    enumerate_session = _make_session(execute_rows=[(str(org_id), "Acme Inc", "cus_1")])
    reconcile_session = _make_session()

    local_sub = SimpleNamespace(
        stripe_subscription_id="sub_1", status="active", cancel_at_period_end=False
    )
    remote_sub = SimpleNamespace(status="active", cancel_at_period_end=False)

    with (
        patch(
            "app.workers.tasks.billing.worker_session_factory",
            side_effect=_routing_factory(enumerate_session, reconcile_session),
        ),
        patch("app.workers.tasks.billing.set_rls_bypass", return_value=object()),
        patch("app.workers.tasks.billing.reset_rls_context"),
        patch("app.workers.tasks.billing.apply_session_rls", new_callable=AsyncMock),
        patch(
            "app.modules.subscription.repository.SubscriptionRepository.get_by_org",
            AsyncMock(return_value=local_sub),
        ),
        patch("app.integrations.stripe.retrieve_subscription", return_value=remote_sub),
        patch(
            "app.modules.subscription.service.SubscriptionService.apply_subscription_event",
            new_callable=AsyncMock,
        ) as mock_apply,
        patch(
            "app.modules.audit_log.service.AuditLogService.record",
            new_callable=AsyncMock,
        ) as mock_audit,
    ):
        from app.workers.tasks.billing import _reconcile_async

        result = await _reconcile_async()

    assert result["reconciled"] == 1
    assert result["drift_detected"] == 0
    mock_apply.assert_not_awaited()
    mock_audit.assert_not_awaited()
