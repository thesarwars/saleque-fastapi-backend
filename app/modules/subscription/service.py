"""SubscriptionService — EPIC-15 (STORY-056).

Owns Stripe customer / subscription / invoice / payment-method lifecycle for
the THREE tables this module owns (``subscriptions``, ``billing_methods``,
``invoices``). Credit balance/ledger (``credit_balances``, ``credit_ledger``)
are owned by the sibling ``CreditService`` (STORY-057, same module) — see
``_credit_service()`` below, used only by ``get_billing_summary`` to
populate its ``credits`` slice.

Modular-monolith boundary
--------------------------
This module never imports ``app.modules.organization.models`` or
``OrganizationRepository``. Every organization read/write goes through a
lazy-imported ``OrganizationService`` (mirrors the existing cross-module
pattern in ``app.modules.organization.service`` for ``PipelineService`` /
``AuditLogService``). Callers pass an already-loaded organization-like
object (see ``_OrgLike`` below) rather than an id this module would have to
look up itself.

Stripe seam
-----------
All Stripe calls go through the ``app.integrations.stripe`` MODULE (imported
as ``stripe_billing``, never individual function imports) so tests can
monkeypatch e.g. ``app.integrations.stripe.create_customer`` directly — that
module is the single mock seam for Stripe across the whole app.

Webhook reliability (ADR-0009 / STORY-056)
-------------------------------------------
Stripe delivers webhook events out of order. ``apply_subscription_event``
therefore never trusts the (possibly stale) event payload for anything
beyond the subscription id — it re-fetches authoritative state via
``stripe_billing.retrieve_subscription`` before writing.
"""

from __future__ import annotations

import datetime
import logging
import uuid
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.integrations import stripe as stripe_billing
from app.modules.subscription.credit_service import CreditService
from app.modules.subscription.repository import (
    BillingMethodRepository,
    InvoiceRepository,
    SubscriptionRepository,
)
from app.modules.subscription.schemas import (
    BillingMethodOut,
    BillingSummaryOut,
    InvoiceOut,
    PlanCatalogItemOut,
    PlanCatalogOut,
    PlanSummaryOut,
)

logger = logging.getLogger(__name__)


class _OrgLike(Protocol):
    """Structural shape this module needs from an organization row.

    Deliberately NOT ``app.modules.organization.models.Organization`` — this
    module must never import that model (modular-monolith boundary). The
    real ORM instance satisfies this protocol structurally; so does any
    lightweight stand-in used by tests.
    """

    id: uuid.UUID
    name: str
    stripe_customer_id: str | None
    default_currency: str


# Stripe subscription.status -> local app-level status. 'resumed' is NOT a
# Stripe status value (it is a webhook *event* type) — a resumed
# subscription simply reports back as 'active' (or 'trialing' if the trial
# has not ended yet), both already covered by this map.
_STRIPE_STATUS_MAP: dict[str, str] = {
    "trialing": "trialing",
    "active": "active",
    "past_due": "past_due",
    "unpaid": "past_due",
    "incomplete": "past_due",
    "incomplete_expired": "expired",
    "paused": "paused",
    "canceled": "canceled",
}

#: App-level status allow-list (dev-docs subscriptions.md's enum + 'paused').
ALLOWED_STATUSES = frozenset(_STRIPE_STATUS_MAP.values())

_SUBSCRIPTION_CREATED_OR_UPDATED = {
    "customer.subscription.created",
    "customer.subscription.updated",
}
_SUBSCRIPTION_DELETED = "customer.subscription.deleted"


def _map_status(stripe_status: str) -> str:
    status = _STRIPE_STATUS_MAP.get(stripe_status)
    if status is None:
        logger.warning("billing.unknown_stripe_status status=%s", stripe_status)
        return "past_due"
    return status


def _stripe_id(value: Any) -> str:
    """Return the string id of a Stripe object, or pass through a plain string id."""
    if isinstance(value, str):
        return value
    return str(getattr(value, "id", value))


def _epoch_to_dt(ts: int) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)


def _epoch_to_dt_or_none(ts: int | None) -> datetime.datetime | None:
    return _epoch_to_dt(ts) if ts is not None else None


#: plan_id -> display name for the Billing page's Plan Summary card.
_PLAN_DISPLAY_NAMES: dict[str, str] = {"silver": "Silver", "gold": "Gold"}


def _plan_display_name(plan_id: str) -> str:
    return _PLAN_DISPLAY_NAMES.get(plan_id, plan_id.title())


async def _notify_billing_payment_failed(
    session: AsyncSession,
    *,
    org: Any,
    invoice_id: str,
) -> list[uuid.UUID]:
    """Create a billing.payment_failed notification for the org owner.

    SYSTEM notification — this runs in the Stripe webhook (RLS-bypass, no
    acting user to exclude). Recipient is ``org.owner_user_id``, the only
    billing-responsible user cleanly reachable without new cross-module
    plumbing (mirrors ``_notify_task_assigned`` in app/modules/task/service.py
    and ``_notify_mention_in_note`` in app/modules/activity/service.py).
    Returns the list of newly-inserted notification ids (may be empty).
    """
    owner_id = getattr(org, "owner_user_id", None)
    if owner_id is None:
        return []

    from app.modules.organization.service import OrganizationService  # noqa: PLC0415

    workspaces = await OrganizationService(session).list_workspaces_for_org(org.id)
    if not workspaces:
        return []
    workspace = next((w for w in workspaces if w.is_default), workspaces[0])

    from app.modules.notification.service import NotificationService  # noqa: PLC0415

    notif_svc = NotificationService(session)
    return await notif_svc.create(
        event_kind="billing.payment_failed",
        payload={
            "invoice_id": invoice_id,
            "organization_id": str(org.id),
        },
        recipients=[owner_id],
        channels=["in_app", "email"],
        dedup_key=f"billing.payment_failed:{invoice_id}",
        workspace_id=workspace.id,
        deep_link="/settings/billing",
    )


class SubscriptionService:
    def __init__(self, session: AsyncSession, settings: Settings | None = None) -> None:
        self._session = session
        self._settings: Settings = settings or get_settings()
        self._subscriptions = SubscriptionRepository(session)
        self._invoices = InvoiceRepository(session)
        self._billing_methods = BillingMethodRepository(session)
        self._price_to_plan, self._plan_to_price = self._build_price_maps(self._settings)
        self._plan_catalog = self._build_plan_catalog(self._settings)

    @staticmethod
    def _build_price_maps(
        settings: Settings,
    ) -> tuple[dict[str, tuple[str, str]], dict[tuple[str, str], str]]:
        price_to_plan = {
            settings.stripe_price_silver_monthly: ("silver", "monthly"),
            settings.stripe_price_silver_yearly: ("silver", "yearly"),
            settings.stripe_price_gold_monthly: ("gold", "monthly"),
            settings.stripe_price_gold_yearly: ("gold", "yearly"),
        }
        plan_to_price = {plan_cycle: price for price, plan_cycle in price_to_plan.items()}
        return price_to_plan, plan_to_price

    @staticmethod
    def _build_plan_catalog(settings: Settings) -> dict[tuple[str, str], int]:
        """Config-driven, integer-cents plan price catalog keyed by (plan_id, cycle).

        Free is hardcoded at 0 cents elsewhere (not a config field — see the
        free/no-subscription slice in ``get_billing_summary``).
        """
        return {
            ("silver", "monthly"): settings.plan_price_silver_monthly_cents,
            ("silver", "yearly"): settings.plan_price_silver_yearly_cents,
            ("gold", "monthly"): settings.plan_price_gold_monthly_cents,
            ("gold", "yearly"): settings.plan_price_gold_yearly_cents,
        }

    def _org_service(self) -> Any:
        """Lazy import — the ONLY path this module uses to touch organizations."""
        from app.modules.organization.service import OrganizationService

        return OrganizationService(self._session)

    def _price_for(self, plan_id: str, cycle: str) -> str:
        price_id = self._plan_to_price.get((plan_id, cycle))
        if price_id is None:
            raise ValueError(f"No Stripe price configured for plan_id={plan_id!r} cycle={cycle!r}")
        return price_id

    def _plan_cycle_for(self, price_id: str) -> tuple[str, str] | None:
        return self._price_to_plan.get(price_id)

    # ------------------------------------------------------------------
    # Customer provisioning
    # ------------------------------------------------------------------

    async def ensure_stripe_customer(self, org: _OrgLike) -> str:
        """Idempotently ensure *org* has a Stripe customer; return its id.

        No Stripe call is made when ``org.stripe_customer_id`` is already
        set — this is what makes org creation's eager-provisioning hook and
        a later on-demand checkout/portal call safe to both invoke this
        method without double-creating a Stripe customer.
        """
        if org.stripe_customer_id:
            return org.stripe_customer_id
        customer_id = stripe_billing.create_customer(str(org.id), name=org.name)
        await self._org_service().set_stripe_customer_id(org.id, customer_id)
        org.stripe_customer_id = customer_id
        return customer_id

    # ------------------------------------------------------------------
    # Checkout / billing portal
    # ------------------------------------------------------------------

    async def create_subscription_checkout(
        self,
        org: _OrgLike,
        *,
        plan_id: str,
        cycle: str,
        success_url: str,
        cancel_url: str,
    ) -> str:
        """Return a Stripe Checkout URL for starting/changing a subscription."""
        customer_id = await self.ensure_stripe_customer(org)
        price_id = self._price_for(plan_id, cycle)
        return stripe_billing.create_subscription_checkout_session(
            customer_id, price_id, success_url, cancel_url
        )

    async def create_portal_session(self, org: _OrgLike, *, return_url: str) -> str:
        """Return a Stripe Billing Portal URL for card/invoice management."""
        customer_id = await self.ensure_stripe_customer(org)
        return stripe_billing.create_billing_portal_session(customer_id, return_url)

    # ------------------------------------------------------------------
    # Webhook event handlers
    # ------------------------------------------------------------------

    async def apply_subscription_event(self, event: Any) -> None:
        """Handle ``customer.subscription.{created,updated,paused,resumed,deleted}``.

        Event routing:
          - created / updated -> upsert with the re-fetched mapped status +
            cancel_at_period_end + derived plan_id, and push plan_id onto
            the organization.
          - paused / resumed -> upsert status only (re-fetched status is
            already 'paused' / 'active' / 'trialing' as appropriate); the
            organization's plan_id is left untouched.
          - deleted -> force status='canceled' and downgrade the
            organization to the free plan.
        """
        event_type: str = event.type
        stripe_subscription_id = event.data.object.id

        sub = stripe_billing.retrieve_subscription(stripe_subscription_id)
        customer_id = _stripe_id(sub.customer)

        org_service = self._org_service()
        org = await org_service.get_by_stripe_customer_id(customer_id)
        if org is None:
            logger.warning(
                "billing.subscription_event_unknown_customer customer_id=%s event_type=%s",
                customer_id,
                event_type,
            )
            return

        item = sub.items.data[0]
        plan_cycle = self._plan_cycle_for(item.price.id)
        if plan_cycle is None:
            logger.warning(
                "billing.unknown_stripe_price price_id=%s event_type=%s",
                item.price.id,
                event_type,
            )
            return
        plan_id, cycle = plan_cycle

        status = "canceled" if event_type == _SUBSCRIPTION_DELETED else _map_status(sub.status)

        await self._subscriptions.upsert(
            organization_id=org.id,
            stripe_subscription_id=sub.id,
            stripe_customer_id=customer_id,
            plan_id=plan_id,
            cycle=cycle,
            status=status,
            current_period_start=_epoch_to_dt(item.current_period_start),
            current_period_end=_epoch_to_dt(item.current_period_end),
            cancel_at_period_end=bool(sub.cancel_at_period_end),
            trial_end=_epoch_to_dt_or_none(sub.trial_end),
        )

        if event_type in _SUBSCRIPTION_CREATED_OR_UPDATED:
            await org_service.set_plan_id(org.id, plan_id)
        elif event_type == _SUBSCRIPTION_DELETED:
            await org_service.set_plan_id(org.id, "free")
        # paused / resumed: status already reflects the mapped Stripe
        # status above; the org keeps its existing plan_id.

    async def apply_invoice_event(self, event: Any) -> list[uuid.UUID]:
        """Handle ``invoice.paid`` / ``invoice.payment_failed``.

        Returns the list of newly-inserted notification ids produced for a
        ``invoice.payment_failed`` event (empty for ``invoice.paid`` / unknown
        customer / no owner). Callers MUST enqueue fanout POST-COMMIT by
        calling ``notification.service.enqueue_fanout(...)``.
        """
        event_type: str = event.type
        invoice = event.data.object
        customer_id = _stripe_id(invoice.customer)

        org_service = self._org_service()
        org = await org_service.get_by_stripe_customer_id(customer_id)
        if org is None:
            logger.warning(
                "billing.invoice_event_unknown_customer customer_id=%s event_type=%s",
                customer_id,
                event_type,
            )
            return []

        now = datetime.datetime.now(datetime.UTC)
        if event_type == "invoice.paid":
            status, paid_at = "paid", now
        elif event_type == "invoice.payment_failed":
            status, paid_at = "failed", None
        else:
            logger.warning("billing.unhandled_invoice_event event_type=%s", event_type)
            return []

        await self._invoices.upsert(
            organization_id=org.id,
            stripe_invoice_id=invoice.id,
            invoice_number=getattr(invoice, "number", None) or invoice.id,
            description=getattr(invoice, "description", None),
            amount_cents=int(invoice.amount_due),
            currency=str(getattr(invoice, "currency", "usd")).upper(),
            status=status,
            issued_at=_epoch_to_dt(invoice.created),
            paid_at=paid_at,
            pdf_url=getattr(invoice, "invoice_pdf", None),
        )

        if event_type != "invoice.payment_failed":
            return []

        subscription_ref = getattr(invoice, "subscription", None)
        if subscription_ref is not None:
            await self._mark_subscription_past_due(_stripe_id(subscription_ref))

        return await _notify_billing_payment_failed(
            self._session, org=org, invoice_id=invoice.id
        )

    async def _mark_subscription_past_due(self, stripe_subscription_id: str) -> None:
        existing = await self._subscriptions.get_by_stripe_id(stripe_subscription_id)
        if existing is None:
            return
        await self._subscriptions.upsert(
            organization_id=existing.organization_id,
            stripe_subscription_id=existing.stripe_subscription_id,
            stripe_customer_id=existing.stripe_customer_id,
            plan_id=existing.plan_id,
            cycle=existing.cycle,
            status="past_due",
            current_period_start=existing.current_period_start,
            current_period_end=existing.current_period_end,
            cancel_at_period_end=existing.cancel_at_period_end,
            trial_end=existing.trial_end,
        )

    async def apply_payment_method_event(self, event: Any) -> None:
        """Handle ``payment_method.attached`` (and similar) events."""
        pm = event.data.object
        customer_id = _stripe_id(getattr(pm, "customer", None))

        org = await self._org_service().get_by_stripe_customer_id(customer_id)
        if org is None:
            logger.warning(
                "billing.payment_method_event_unknown_customer customer_id=%s", customer_id
            )
            return

        card = getattr(pm, "card", None)
        if card is not None:
            brand = getattr(card, "brand", "") or ""
            last4 = getattr(card, "last4", "") or ""
            exp_month = int(getattr(card, "exp_month", 0) or 0)
            exp_year = int(getattr(card, "exp_year", 0) or 0)
        else:
            # Non-card payment methods (e.g. Stripe Link) have no ``card``
            # object — fall back to the Stripe ``type`` (e.g. "link") as the
            # displayable brand so the billing page is never blank.
            brand = getattr(pm, "type", "") or ""
            last4 = ""
            exp_month = 0
            exp_year = 0
        await self._billing_methods.upsert(
            organization_id=org.id,
            stripe_payment_method_id=pm.id,
            brand=brand,
            last4=last4,
            exp_month=exp_month,
            exp_year=exp_year,
            is_primary=False,
        )

    # ------------------------------------------------------------------
    # Billing summary (read-only, STORY-058)
    # ------------------------------------------------------------------

    def _credit_service(self) -> CreditService:
        """Same-module import (not lazy — no cross-module boundary here)."""
        return CreditService(self._session, self._settings)

    async def get_billing_summary(self, org: _OrgLike) -> BillingSummaryOut:
        """Aggregate the org's plan, billing methods, recent invoices, and credits.

        Read-only for the plan/methods/invoices slices — no Stripe call is
        made there. The credits slice calls ``CreditService.get_credit_summary``,
        which LAZILY CREATES the org's ``credit_balances`` row on first read
        (STORY-057) — so unlike the other slices, this one write can happen
        under the hood; the caller must still ``session.commit()`` (or the
        create is rolled back) since this method itself never commits.
        """
        currency = getattr(org, "default_currency", None) or "USD"
        sub = await self._subscriptions.get_by_org(org.id)
        if sub is None:
            plan = PlanSummaryOut(
                plan_id="free",
                name="Free",
                price_cents=0,
                currency=currency,
                cycle=None,
                status="free",
                current_period_end=None,
                cancel_at_period_end=False,
                trial_end=None,
            )
        else:
            plan = PlanSummaryOut(
                plan_id=sub.plan_id,
                name=_plan_display_name(sub.plan_id),
                price_cents=self._plan_catalog.get((sub.plan_id, sub.cycle), 0),
                currency=currency,
                cycle=sub.cycle,
                status=sub.status,
                current_period_end=sub.current_period_end,
                cancel_at_period_end=sub.cancel_at_period_end,
                trial_end=sub.trial_end,
            )

        methods = await self._billing_methods.list_for_org(org.id)
        invoices = await self._invoices.get_by_org(org.id)
        credits = await self._credit_service().get_credit_summary(org)

        return BillingSummaryOut(
            plan=plan,
            methods=[BillingMethodOut.model_validate(m) for m in methods],
            invoices=[InvoiceOut.model_validate(i) for i in invoices[:10]],
            credits=credits,
        )

    # ------------------------------------------------------------------
    # Plan catalog (read-only, STORY-058)
    # ------------------------------------------------------------------

    async def get_plan_catalog(self, org: _OrgLike) -> PlanCatalogOut:
        """Return the 4 paid (plan_id, cycle) offerings for the Upgrade dialog.

        Sourced from ``self._plan_catalog`` (built once in ``__init__`` via
        ``_build_plan_catalog``) — the same single source of truth
        ``get_billing_summary`` uses for ``price_cents``. ``currency`` is
        derived the same way as ``get_billing_summary``: the org's
        ``default_currency``, falling back to ``"USD"``.
        """
        currency = getattr(org, "default_currency", None) or "USD"
        return PlanCatalogOut(
            plans=[
                PlanCatalogItemOut(
                    plan_id=plan_id,
                    name=_plan_display_name(plan_id),
                    cycle=cycle,
                    price_cents=price_cents,
                    currency=currency,
                )
                for (plan_id, cycle), price_cents in self._plan_catalog.items()
            ]
        )
