"""CreditService — EPIC-15 (STORY-057).

Owns the two credit tables this module also owns (``credit_balances``,
``credit_ledger``) — see ``app.modules.subscription.models``'s module
docstring for why they live alongside the STORY-056 billing tables rather
than under a separate ``workspace_id``-scoped module.

Style mirrors ``SubscriptionService`` exactly:
  - Stripe calls go through the ``app.integrations.stripe`` MODULE (imported
    as ``stripe_billing``), never individual function imports.
  - Cross-module organization reads go through a lazily-imported
    ``OrganizationService`` where needed; ``SubscriptionService`` itself is
    imported directly (same module, no lazy import needed) purely to reuse
    ``ensure_stripe_customer`` rather than duplicating that logic.
  - Callers pass an already-loaded ``_OrgLike`` object (see
    ``service.py``'s ``_OrgLike`` protocol) rather than an id this module
    would have to look up itself.

Ledger-as-source-of-truth
--------------------------
``credit_balances`` is a cache: every mutating operation appends a
``credit_ledger`` row FIRST (well, in the same transaction) and then updates
the cached total — never the other way around. ``credit_ledger`` rows are
sums reconcilable against ``credit_balances`` per bucket (see
``dev-docs-main/specs/schemas/credit_ledger.md``'s reconciliation note).

Idempotency
-----------
``grant_pack`` is guarded by ``reason`` acting as a stable idempotency key
(e.g. ``f"stripe_checkout_session:{session.id}"``) — a replayed webhook
delivery that reaches this method twice (the outer Redis event-id guard in
``api/webhooks.py`` should normally prevent this, but this method must not
rely on that alone) is a no-op on the second call.

Auto-recharge / low-credit — SCOPED (STORY-057)
------------------------------------------------
This service persists ``auto_recharge_enabled`` / ``auto_recharge_pack_size``
and the PATCH endpoint that toggles them. It deliberately does NOT implement:
  - the actual off-session recharge CHARGE (creating a new PaymentIntent /
    Checkout Session when credits run low), or
  - emitting the ``ai.credits_low`` event.
Both depend on EPIC-12 (AI hub / credit consumption), which does not exist
yet in this codebase — there is no ``consume`` ledger writer to ever trigger
the 80%-used threshold. See ``is_low_credit`` below for the (currently
unused) threshold helper, ready for EPIC-12 to call once AI consumption
lands.
"""

from __future__ import annotations

import datetime
import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.integrations import stripe as stripe_billing
from app.modules.subscription.models import CreditBalance
from app.modules.subscription.repository import (
    CreditBalanceRepository,
    CreditLedgerRepository,
    SubscriptionRepository,
)
from app.modules.subscription.schemas import (
    CREDIT_PACK_SIZES,
    CreditPackCatalogOut,
    CreditPackOut,
    CreditSummaryOut,
)

logger = logging.getLogger(__name__)

_DEFAULT_CYCLE_LENGTH = datetime.timedelta(days=30)


class CreditService:
    """Accepts the same structural ``_OrgLike`` shape as ``SubscriptionService``
    (``id``, ``name``, ``stripe_customer_id``, ``default_currency``) — not
    re-imported here to avoid a hard dependency on ``service.py`` at module
    load time; ``org: Any`` below is that shape.
    """

    def __init__(self, session: AsyncSession, settings: Settings | None = None) -> None:
        self._session = session
        self._settings: Settings = settings or get_settings()
        self._balances = CreditBalanceRepository(session)
        self._ledger = CreditLedgerRepository(session)
        self._subscriptions = SubscriptionRepository(session)
        self._pack_catalog = self._build_pack_catalog(self._settings)
        self._price_to_pack, self._pack_to_price = self._build_price_maps(self._settings)

    @staticmethod
    def _build_pack_catalog(settings: Settings) -> dict[int, int]:
        """Config-driven, integer-cents credit-pack price catalog keyed by pack size.

        Keyed over ``CREDIT_PACK_SIZES`` (the single source of truth for
        valid pack sizes — also used by the ``CreditCheckoutIn`` /
        ``AutoRechargeIn`` pydantic validators) so adding a pack size only
        requires updating that one tuple plus its settings field.
        """
        cents_by_pack = {
            100: settings.pack_price_100_cents,
            500: settings.pack_price_500_cents,
            1000: settings.pack_price_1000_cents,
        }
        return {pack: cents_by_pack[pack] for pack in CREDIT_PACK_SIZES}

    @staticmethod
    def _build_price_maps(settings: Settings) -> tuple[dict[str, int], dict[int, str]]:
        price_by_pack = {
            100: settings.stripe_price_pack_100,
            500: settings.stripe_price_pack_500,
            1000: settings.stripe_price_pack_1000,
        }
        pack_to_price = {pack: price_by_pack[pack] for pack in CREDIT_PACK_SIZES}
        price_to_pack = {price: pack for pack, price in pack_to_price.items()}
        return price_to_pack, pack_to_price

    def _price_for_pack(self, pack: int) -> str:
        price_id = self._pack_to_price.get(pack)
        if price_id is None:
            raise ValueError(f"No Stripe price configured for pack={pack!r}")
        return price_id

    # ------------------------------------------------------------------
    # Balance lookup / lazy creation
    # ------------------------------------------------------------------

    async def get_or_create_balance(self, org: Any) -> CreditBalance:
        """Return the org's ``credit_balances`` row, lazily creating it.

        ``monthly_free_total`` defaults to ``settings.credit_monthly_free_total``;
        ``cycle_reset_at`` defaults to the org's subscription
        ``current_period_end`` when a subscription exists, else
        ``now() + 30 days``.
        """
        existing = await self._balances.get(org.id)
        if existing is not None:
            return existing

        cycle_reset_at = await self._default_cycle_reset_at(org.id)
        return await self._balances.create_if_missing(
            organization_id=org.id,
            monthly_free_total=self._settings.credit_monthly_free_total,
            cycle_reset_at=cycle_reset_at,
        )

    async def _default_cycle_reset_at(self, organization_id: uuid.UUID) -> datetime.datetime:
        sub = await self._subscriptions.get_by_org(organization_id)
        if sub is not None:
            return sub.current_period_end
        return datetime.datetime.now(datetime.UTC) + _DEFAULT_CYCLE_LENGTH

    @staticmethod
    def _to_summary(balance: CreditBalance) -> CreditSummaryOut:
        return CreditSummaryOut(
            monthly_free_total=balance.monthly_free_total,
            monthly_free_used=balance.monthly_free_used,
            additional_credits_total=balance.additional_credits_total,
            additional_credits_used=balance.additional_credits_used,
            auto_recharge_enabled=balance.auto_recharge_enabled,
            auto_recharge_pack_size=balance.auto_recharge_pack_size,
            cycle_reset_at=balance.cycle_reset_at,
        )

    async def get_credit_summary(self, org: Any) -> CreditSummaryOut:
        balance = await self.get_or_create_balance(org)
        return self._to_summary(balance)

    # ------------------------------------------------------------------
    # Pack catalog (read-only)
    # ------------------------------------------------------------------

    async def get_pack_catalog(self, org: Any) -> CreditPackCatalogOut:
        """Return the 3 credit-pack offerings for the Buy Credits dialog.

        ``currency`` is derived the same way as ``SubscriptionService``'s
        catalogs: the org's ``default_currency``, falling back to ``"USD"``.
        """
        currency = getattr(org, "default_currency", None) or "USD"
        return CreditPackCatalogOut(
            packs=[
                CreditPackOut(pack=pack, credits=pack, price_cents=price_cents, currency=currency)
                for pack, price_cents in self._pack_catalog.items()
            ]
        )

    # ------------------------------------------------------------------
    # Checkout
    # ------------------------------------------------------------------

    async def create_credit_pack_checkout(
        self,
        org: Any,
        *,
        pack: int,
        success_url: str,
        cancel_url: str,
    ) -> str:
        """Return a Stripe Checkout URL (one-off ``mode=payment``) for a credit pack."""
        from app.modules.subscription.service import SubscriptionService

        sub_service = SubscriptionService(self._session, self._settings)
        customer_id = await sub_service.ensure_stripe_customer(org)
        price_id = self._price_for_pack(pack)
        metadata = {
            "kind": "credit_pack",
            "organization_id": str(org.id),
            "pack": str(pack),
            "credits": str(pack),
        }
        return stripe_billing.create_credit_pack_checkout_session(
            customer_id, price_id, success_url, cancel_url, metadata
        )

    # ------------------------------------------------------------------
    # Grant (webhook-driven)
    # ------------------------------------------------------------------

    async def grant_pack(
        self,
        org: Any,
        pack_credits: int,
        *,
        invoice_id: uuid.UUID | None = None,
        reason: str,
    ) -> CreditBalance:
        """Append a ``grant_pack`` ledger row and increment ``additional_credits_total``.

        Idempotent on *reason*: if a ``grant_pack`` row with this exact
        ``reason`` already exists for the org, this is a no-op that returns
        the current balance unchanged (guards against a replayed Stripe
        webhook delivery reaching this method twice).
        """
        balance = await self.get_or_create_balance(org)

        existing = await self._ledger.get_by_reason(org.id, kind="grant_pack", reason=reason)
        if existing is not None:
            logger.info(
                "billing.credit_grant_pack_replayed organization_id=%s reason=%s",
                org.id,
                reason,
            )
            return balance

        await self._ledger.append(
            organization_id=org.id,
            kind="grant_pack",
            delta=pack_credits,
            bucket="additional",
            reason=reason,
            invoice_id=invoice_id,
            created_by=None,
        )
        return await self._balances.increment_additional_total(org.id, pack_credits)

    # ------------------------------------------------------------------
    # Auto-recharge toggle
    # ------------------------------------------------------------------

    async def set_auto_recharge(
        self, org: Any, *, enabled: bool, pack_size: int | None
    ) -> CreditSummaryOut:
        await self.get_or_create_balance(org)  # ensure the row exists first
        balance = await self._balances.set_auto_recharge(
            org.id, enabled=enabled, pack_size=pack_size
        )
        return self._to_summary(balance)

    # ------------------------------------------------------------------
    # Low-credit threshold — helper only; EPIC-12 wires the caller
    # ------------------------------------------------------------------

    def is_low_credit(self, balance: CreditBalance) -> bool:
        """Return True once >= ``credit_low_threshold_pct`` of total credits are used.

        NOT called anywhere yet — there is no ``consume`` ledger writer
        until EPIC-12 (AI hub) lands. Once it does, EPIC-12's consume path
        should call this after each debit and emit ``ai.credits_low`` on the
        transition into "low" (see the module docstring's Auto-recharge /
        low-credit section for what is explicitly deferred).
        """
        total = balance.monthly_free_total + balance.additional_credits_total
        used = balance.monthly_free_used + balance.additional_credits_used
        if total <= 0:
            return used > 0
        return (used / total) * 100 >= self._settings.credit_low_threshold_pct
