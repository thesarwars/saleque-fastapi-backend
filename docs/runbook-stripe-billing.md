# Runbook: Stripe Billing

**Webhook:** `POST /webhooks/stripe` (unauthenticated, Stripe-signed)
**Reconcile task:** `billing.reconcile` — `app/workers/tasks/billing.py`
**Beat schedule:** daily at **02:30 UTC**
**Tables:** `subscriptions`, `billing_methods`, `invoices` (all org-scoped, `FORCE ROW LEVEL SECURITY`)
**Epic / Story:** EPIC-15 / STORY-056

---

## Overview

Stripe is the source of truth for billing. Saleque keeps a **local mirror** of
subscription / invoice / payment-method state so the app can render billing
information without a synchronous Stripe call. State reaches the mirror two ways:

1. **Webhooks (primary, real-time).** Stripe posts signed events to
   `POST /webhooks/stripe`. The handler verifies the signature, de-duplicates on
   the Stripe event id (Redis, 24 h TTL), and updates the mirror plus
   `organizations.plan_id`.
2. **Nightly reconcile (safety net).** `billing.reconcile` (02:30 UTC) re-fetches
   authoritative state from Stripe and corrects drift left by a missed event.

Stripe customers are provisioned:

- **Eagerly at org signup** — fail-open, so a Stripe outage never blocks signup.
  On failure `stripe_customer_id` is left `NULL` and backfilled by the nightly
  reconcile.
- **On-demand** at the first checkout / billing-portal open.

A **free** org has `plan_id='free'` and **no** `subscriptions` row. A row is
created only on the first paid Checkout.

## Webhook events handled

| Stripe event | Local effect |
|---|---|
| `customer.subscription.created` / `.updated` | upsert `subscriptions` row (status, plan, cycle, period, `cancel_at_period_end`) + set `organizations.plan_id` |
| `customer.subscription.paused` | status → `paused` |
| `customer.subscription.resumed` | status → `active` / `trialing` |
| `customer.subscription.deleted` | status → `canceled` + `organizations.plan_id = 'free'` |
| `invoice.paid` | invoice → `paid` (+ `paid_at`) |
| `invoice.payment_failed` | invoice → `failed` + subscription → `past_due` |
| `payment_method.attached` | upsert `billing_methods` row |
| anything else | `200` no-op |

Status mapping (Stripe → local): `trialing`→`trialing`, `active`→`active`,
`past_due`/`unpaid`/`incomplete`→`past_due`, `incomplete_expired`→`expired`,
`paused`→`paused`, `canceled`→`canceled`. A cancel-at-period-end subscription
stays `active` with `cancel_at_period_end=true` until Stripe finally deletes it.

**Idempotency & retries.** Each event id is stored in Redis
(`stripe:webhook:<event_id>`, 24 h). A replayed event is a `200` no-op. If a
handler raises, the Redis key is released and the endpoint returns `5xx` so
Stripe retries.

## Common operational tasks

### Refund a payment

1. Stripe Dashboard → **Payments** → select the charge → **Refund**.
2. The money movement happens entirely in Stripe and is authoritative there.
   **Note:** this story does not yet mirror refunds into the local `invoices`
   table — there is no `invoice.refunded` handler, and the nightly reconcile
   compares *subscription* state only, not invoice status. The local invoice row
   keeps its prior status until a later story adds refund handling.

### Manually change an org's plan

1. Stripe Dashboard → **Customers** → the customer → **Subscriptions** → update
   the price (or cancel the subscription).
2. Stripe fires `customer.subscription.updated` (or `.deleted`); the webhook
   updates the local `subscriptions` row and `organizations.plan_id` within
   seconds.
3. If the change did not reflect locally (a missed webhook), **resend the
   event**: Dashboard → **Developers → Events** → find the event → **Resend**.
   This is the fastest recovery for a missed subscription event; failing that,
   the nightly reconcile also catches the drift (including a *plan-only* change
   whose status is unchanged — see below).

### Force a reconcile

```
celery -A app.workers.celery_app call billing.reconcile
```

or inside the running container / venv:

```python
import asyncio
from app.workers.tasks.billing import _reconcile_async
asyncio.run(_reconcile_async())
```

Reconcile (1) **backfills** any org whose `stripe_customer_id` is `NULL`, and
(2) for each org with a local subscription row, compares `status`,
`cancel_at_period_end`, **and the derived `plan_id` / `cycle`** against Stripe
and **write-through-corrects** drift by replaying the change through the same
handler the webhook uses (logging `billing.drift_detected` and writing an audit
row). A plan-only change (e.g. silver → gold, both `active`) that missed its
webhook is therefore caught on the next nightly run; the `plan` key in the
`billing.drift_detected` audit metadata records the local→remote plan delta.

## Configuration

Env vars (see `.env.example`): `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`,
`STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_{SILVER,GOLD}_{MONTHLY,YEARLY}`.

Local webhook testing:

```
stripe listen --forward-to localhost:8000/webhooks/stripe
```

Copy the printed `whsec_…` secret into `STRIPE_WEBHOOK_SECRET`.

## Audit trail

| Action | Emitted by | Metadata |
|---|---|---|
| `billing.customer_provisioned` / `billing.customer_provision_failed` | signup eager hook (`OrganizationService`) | `stripe_customer_id` on success |
| `billing.plan_changed` | webhook, on `organizations.plan_id` transition | `from`, `to`, `stripe_event_id` |
| `billing.drift_detected` | nightly reconcile | field diffs (`status`, `cancel_at_period_end`) |
