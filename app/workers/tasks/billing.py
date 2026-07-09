"""Celery task: nightly Stripe billing reconciliation — EPIC-15 (STORY-056), T8.

Purpose
-------
Webhooks can be missed (Stripe outage, a deploy window, a bug). This nightly
sweep is the safety net:

  1. Backfill — any organization whose ``stripe_customer_id`` is still NULL
     (e.g. the eager provisioning hook in
     ``OrganizationService._provision_stripe_customer`` failed-open at
     signup time) gets a Stripe customer provisioned now, via the exact same
     ``SubscriptionService.ensure_stripe_customer`` idempotent path used
     everywhere else.

  2. Drift detection — every organization WITH a Stripe customer and a local
     ``subscriptions`` mirror row has that row's ``status`` /
     ``cancel_at_period_end`` compared against Stripe's authoritative state
     (``retrieve_subscription``). A mismatch means a webhook was missed; the
     local row is corrected by dispatching a synthetic event through
     ``SubscriptionService.apply_subscription_event`` (write-through reuse —
     no duplicated status/plan-mapping logic), a ``billing.drift_detected``
     warning is logged, and an audit row is written. There is no
     backoffice consumer yet (EPIC-25 deferred) — this only emits the signal.

Worker RLS pattern (mirrors app.workers.tasks.trash_purge)
------------------------------------------------------------
- Phase 1 (enumeration): a single raw-SQL pass under ``set_rls_bypass(True)``
  lists every organization's id/name/stripe_customer_id. No ORM models are
  loaded in this phase.
- Phase 2 (per-org): a fresh ``worker_session_factory()`` session (NullPool —
  Celery-safe) is opened per organization, ``apply_session_rls(session,
  RlsContext(organization_id=..., bypass=False))`` is applied INSIDE
  ``session.begin()`` (billing tables are org-scoped only; no
  ``workspace_id``), then the backfill/reconcile logic runs and commits in
  that same transaction. A failure in one org's phase-2 block is logged and
  skipped — it does not abort the run for other organizations.

No Redis is used here — reconciliation is a pure DB/Stripe read-compare-write
job; ``worker_redis()`` must never be opened when it is not needed.

Beat schedule: daily at 02:30 UTC (architect-approved slot; distinct from
the existing :00, :30, 03:00, 04:15, */15, */10 entries).

Manual invocation::

    celery -A app.workers.celery_app call billing.reconcile

    # Python REPL (inside the running container / venv)
    import asyncio
    from app.workers.tasks.billing import _reconcile_async
    asyncio.run(_reconcile_async())
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.rls import RlsContext, apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.integrations import stripe as stripe_billing
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _OrgRow:
    id: uuid.UUID
    name: str
    stripe_customer_id: str | None


# ---------------------------------------------------------------------------
# Celery task entry point
# ---------------------------------------------------------------------------


@celery_app.task(  # type: ignore[untyped-decorator]
    name="billing.reconcile",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def reconcile_billing(self: Any) -> dict[str, int]:
    """Nightly Stripe reconciliation: backfill missing customers + detect drift.

    Returns a dict: ``{"orgs_checked": N, "backfilled": N, "reconciled": N,
    "drift_detected": N}``.
    """
    return asyncio.run(_reconcile_async())


# ---------------------------------------------------------------------------
# Async implementation
# ---------------------------------------------------------------------------


async def _reconcile_async() -> dict[str, int]:
    orgs = await _enumerate_orgs()

    backfilled = 0
    reconciled = 0
    drifted = 0

    for org in orgs:
        if org.stripe_customer_id is None:
            if await _backfill_customer(org):
                backfilled += 1
            continue

        reconciled += 1
        token = set_rls_bypass(True)
        try:
            async with worker_session_factory() as session, session.begin():
                await apply_session_rls(session, RlsContext(organization_id=org.id, bypass=False))
                if await _reconcile_org(session, org):
                    drifted += 1
        except Exception:  # noqa: BLE001
            logger.exception("billing.reconcile_org_failed org_id=%s", org.id)
        finally:
            reset_rls_context(token)

    result = {
        "orgs_checked": len(orgs),
        "backfilled": backfilled,
        "reconciled": reconciled,
        "drift_detected": drifted,
    }
    logger.info("billing.reconcile_completed %s", result)
    return result


async def _enumerate_orgs() -> list[_OrgRow]:
    """Phase 1: list every organization's id/name/stripe_customer_id under RLS bypass."""
    token = set_rls_bypass(True)
    try:
        async with worker_session_factory() as session, session.begin():
            result = await session.execute(
                text(
                    "SELECT id, name, stripe_customer_id FROM organizations "
                    "WHERE deleted_at IS NULL ORDER BY id"
                )
            )
            rows = result.fetchall()
    finally:
        reset_rls_context(token)
    return [
        _OrgRow(id=uuid.UUID(str(row[0])), name=row[1], stripe_customer_id=row[2]) for row in rows
    ]


async def _backfill_customer(org: _OrgRow) -> bool:
    """Provision a missing Stripe customer for *org* (nightly safety net).

    Returns True on success; False on failure (logged — retried on the next
    nightly run, mirrors the fail-open behaviour of the eager signup-time hook).
    """
    from app.modules.subscription.service import SubscriptionService

    token = set_rls_bypass(True)
    try:
        async with worker_session_factory() as session, session.begin():
            await apply_session_rls(session, RlsContext(organization_id=org.id, bypass=False))
            org_like = SimpleNamespace(id=org.id, name=org.name, stripe_customer_id=None)
            try:
                await SubscriptionService(session).ensure_stripe_customer(org_like)
            except Exception:  # noqa: BLE001
                logger.warning("billing.reconcile_backfill_failed org_id=%s", org.id)
                return False
    finally:
        reset_rls_context(token)
    return True


def _remote_plan_cycle(service: Any, remote: Any) -> tuple[str, str] | None:
    """Derive ``(plan_id, cycle)`` from a Stripe subscription's first line
    item's price, or ``None`` when there is no line item or the price is not
    one of the configured plan prices (the webhook path logs unknown prices;
    reconcile simply skips plan drift for them rather than thrashing)."""
    try:
        price_id = remote.items.data[0].price.id
    except (AttributeError, IndexError, KeyError):
        return None
    return service._plan_cycle_for(price_id)


async def _reconcile_org(session: AsyncSession, org: _OrgRow) -> bool:
    """Compare org's local subscription mirror against Stripe truth.

    On drift: corrects the local row via ``SubscriptionService.apply_subscription_event``
    (write-through, reuses the same status/plan-mapping logic the webhook
    handler uses) and emits a ``billing.drift_detected`` warning + audit row.

    Returns True if drift was found (and corrected); False when there is
    nothing to compare (no local subscription row yet), the Stripe lookup
    fails, or the local mirror already matches Stripe.
    """
    from app.modules.audit_log.service import AuditLogService
    from app.modules.subscription.repository import SubscriptionRepository
    from app.modules.subscription.service import SubscriptionService, _map_status

    local = await SubscriptionRepository(session).get_by_org(org.id)
    if local is None:
        return False

    try:
        remote = stripe_billing.retrieve_subscription(local.stripe_subscription_id)
    except Exception:  # noqa: BLE001
        logger.warning(
            "billing.reconcile_stripe_fetch_failed org_id=%s stripe_subscription_id=%s",
            org.id,
            local.stripe_subscription_id,
        )
        return False

    service = SubscriptionService(session)
    remote_status = _map_status(remote.status)
    remote_cancel_at_period_end = bool(remote.cancel_at_period_end)
    # Derive the remote (plan_id, cycle) from the subscription's price so a
    # manual plan change in Stripe that leaves the status unchanged (e.g.
    # silver -> gold, both 'active') is still detected as drift.
    remote_plan_cycle = _remote_plan_cycle(service, remote)

    status_drift = remote_status != local.status
    cancel_drift = remote_cancel_at_period_end != local.cancel_at_period_end
    plan_drift = remote_plan_cycle is not None and remote_plan_cycle != (
        local.plan_id,
        local.cycle,
    )
    if not (status_drift or cancel_drift or plan_drift):
        return False

    diff: dict[str, Any] = {
        "status": {"local": local.status, "remote": remote_status},
        "cancel_at_period_end": {
            "local": local.cancel_at_period_end,
            "remote": remote_cancel_at_period_end,
        },
    }
    if plan_drift:
        diff["plan"] = {
            "local": {"plan_id": local.plan_id, "cycle": local.cycle},
            "remote": {"plan_id": remote_plan_cycle[0], "cycle": remote_plan_cycle[1]},
        }

    # Reuse the webhook's own correction path via a synthetic event — a
    # 'deleted' event type forces the org plan downgrade the same way a real
    # subscription-deletion webhook would; an 'updated' event re-derives and
    # writes through the corrected plan_id/cycle/status.
    event_type = (
        "customer.subscription.deleted"
        if remote_status == "canceled"
        else "customer.subscription.updated"
    )
    synthetic_event = SimpleNamespace(
        type=event_type,
        data=SimpleNamespace(object=SimpleNamespace(id=local.stripe_subscription_id)),
    )
    await service.apply_subscription_event(synthetic_event)

    logger.warning("billing.drift_detected org_id=%s diff=%s", org.id, diff)
    await AuditLogService(session).record(
        action="billing.drift_detected",
        organization_id=org.id,
        user_id=None,
        resource_type="organization",
        resource_id=str(org.id),
        metadata=diff,
    )
    return True
