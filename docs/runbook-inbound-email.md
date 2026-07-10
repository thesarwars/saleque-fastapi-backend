# Runbook — Inbound Email Forwarding Ingestion (STORY-038)

Operational guide for the inbound-email pipeline: how mail flows in, the
failure modes, and how to reprocess a single message.

## Overview

Each workspace exposes a forwarding address:

```
wsp-<workspace_id>@<INBOUND_EMAIL_DOMAIN>      # default domain: in.saleque.app
```

An external MTA / inbound-email provider (CloudMailin, Postmark Inbound, or
equivalent) receives mail sent to that address, converts it to JSON, and
POSTs it to our internal webhook. We parse it, match it to a record, and log
it as an `activities` row.

```
Sender → MTA / provider → POST /api/internal/activities/inbound/email → ActivityService.create_inbound_email → activities table
                                                                                                              ↘ (no match) /inbox "unmatched" queue
```

## The webhook

`POST /api/internal/activities/inbound/email`

Required headers:

| Header | Purpose |
|---|---|
| `X-Webhook-Secret` | Shared secret; must equal `settings.webhook_secret`. |
| `X-Workspace-Id` | Tenant workspace UUID (sets RLS context). |
| `X-Organization-Id` | Tenant organization UUID (sets RLS context). |

Body: `InboundEmailIn` JSON (CloudMailin-style; `populate_by_name` so both the
JSON aliases and field names are accepted):

```jsonc
{
  "from": "alice@acme.com",          // alias of from_
  "to": "wsp-<uuid>@in.saleque.app",
  "subject": "Re: Proposal",
  "text": "plain text body",          // preferred
  "html": "<p>html body</p>",         // sanitized + stripped if text absent
  "spf_result": "pass",               // pass|neutral|none → accept; fail|softfail → reject
  "dkim_result": "pass",
  "headers": {
    "Message-Id": "<abc@mail>",
    "In-Reply-To": "<prev@mail>",
    "References": "<a@mail> <b@mail>"
  },
  "attachments": [
    { "filename": "q.pdf", "content_type": "application/pdf", "content": "<base64>" }
  ]
}
```

### Response semantics (important for provider retry behaviour)

We return **HTTP 200 even for rejections** so the provider does **not** retry a
message we have deliberately dropped. Non-2xx is reserved for cases where a
retry is actually wanted.

| HTTP | Body | Meaning | Provider should |
|---|---|---|---|
| 200 | `{"status":"ok","id":"<uuid>","parent_kind":"lead\|deal\|...\|unmatched"}` | Stored. | Stop. |
| 200 | `{"status":"rejected","reason":"..."}` | Deliberately dropped (see reasons). | Stop (no retry). |
| 401 | error | Bad/missing `X-Webhook-Secret`. | Alert ops; do not retry blindly. |
| 422 | error | Missing/invalid tenant headers (`X-Workspace-Id` / `X-Organization-Id`). | Fix integration config. |

Rejection `reason` values:

| reason | Cause | Where set |
|---|---|---|
| `spf_fail` | `spf_result` ∈ {`fail`,`softfail`} | service (T17) |
| `dkim_fail` | `dkim_result` ∈ {`fail`,`softfail`} | service (T17) |
| `rate_limit_exceeded` | burst limit per sender exceeded | service (T19) |
| `sender_disabled` | sender auto-disabled after spam threshold | service (T19) |
| `workspace_mismatch` | `to` field `wsp-<id>@` disagrees with `X-Workspace-Id` | endpoint anti-spoofing (T20) |

## Matching priority

1. **Email address** found in `from` / `subject` / `text|html` matches a
   non-deleted lead's email in the workspace → linked to that `lead`.
2. **Thread reference** — `In-Reply-To` / `References` matches the
   `message_id` stored in `payload` of a prior `email` activity → reattached to
   that activity's parent (lead/deal/account/task).
3. **Unmatched** — stored with `parent_kind="unmatched"`, `parent_id=NULL`.
   Surfaced in the workspace-wide `/inbox` queue
   (`GET /api/internal/activities/unmatched`).

## Configuration knobs

All in `app/core/config.py` (env aliases in CAPS):

| Setting | Env | Default | Effect |
|---|---|---|---|
| `webhook_secret` | `WEBHOOK_SECRET` | — | Shared secret for the webhook. |
| `inbound_email_domain` | `INBOUND_EMAIL_DOMAIN` | `in.saleque.app` | Domain for derived forwarding addresses. |
| `inbound_rate_limit_max` | `INBOUND_RATE_LIMIT_MAX` | `20` | Max messages per sender per burst window. |
| `inbound_rate_limit_window_seconds` | `INBOUND_RATE_LIMIT_WINDOW_SECONDS` | `60` | Burst window length. |
| `inbound_spam_threshold` | `INBOUND_SPAM_THRESHOLD` | `100` | Messages per spam window before auto-disable. |
| `inbound_spam_window_seconds` | `INBOUND_SPAM_WINDOW_SECONDS` | `3600` | Spam-tracking window length. |

## Rate-limiting & spam (Redis keys)

Rate-limiting is **fail-open**: if Redis is unavailable the message is still
processed (we never drop legitimate mail because Redis blipped).

| Key | TTL | Meaning |
|---|---|---|
| `inbound:rl:{workspace_id}:{from_addr}` | `inbound_rate_limit_window_seconds` | Burst counter. |
| `inbound:spam:{workspace_id}:{from_addr}` | `inbound_spam_window_seconds` | Long-window spam counter. |
| `inbound:disabled:{workspace_id}:{from_addr}` | 86400 (1 day) | Auto-disable flag; presence → `sender_disabled`. |

## Failure modes & remediation

### 1. Provider getting 401 (invalid webhook secret)
- Cause: `X-Webhook-Secret` not configured on the provider, or rotated on our side.
- Fix: confirm `WEBHOOK_SECRET` matches the value configured in the provider's
  webhook settings. Rotate in both places together.

### 2. Provider getting 422 (tenant headers)
- Cause: provider not sending `X-Workspace-Id` / `X-Organization-Id`, or sending
  malformed UUIDs.
- Fix: the provider integration must map the recipient `wsp-<id>@…` (or a stored
  routing rule) to the correct workspace + organization headers.

### 3. Mail rejected as `spf_fail` / `dkim_fail`
- Expected for forged senders. If a *legitimate* sender is being rejected,
  inspect the provider's SPF/DKIM verdict for that domain — the issue is usually
  upstream (sender's DNS) or the forwarding hop breaking the signature.
- Override is intentionally not supported in code; fix authentication at source.

### 4. Legitimate sender hitting `rate_limit_exceeded`
- A sender legitimately bursting above `INBOUND_RATE_LIMIT_MAX` per window.
- Short-term: clear the burst counter — `DEL inbound:rl:{ws}:{from}`.
- Longer-term: raise `INBOUND_RATE_LIMIT_MAX` / window.

### 5. Sender stuck `sender_disabled`
- Auto-disable flag set after crossing `INBOUND_SPAM_THRESHOLD`.
- To re-enable a wrongly-flagged sender, clear the flag (and optionally the
  counters):
  ```
  redis-cli DEL inbound:disabled:{workspace_id}:{from_addr}
  redis-cli DEL inbound:spam:{workspace_id}:{from_addr}
  ```
- The flag also self-expires after 1 day.

### 6. `workspace_mismatch` rejections
- The `to` recipient's encoded `wsp-<id>@` disagrees with the `X-Workspace-Id`
  header — a routing/spoofing signal. Verify the provider derives the workspace
  header from the actual recipient address.

### 7. Everything lands in `/inbox` (unmatched)
- Matching depends on the sender/recipient email appearing as a **lead's email**
  in the workspace, or a thread reference to a prior logged email.
- Expected for first-touch senders with no matching lead. Users triage from
  `/inbox`. If *all* mail is unmatched, check that leads carry email addresses
  and that `payload.message_id` is being stored on outbound/prior email
  activities (needed for thread matching).

### 8. Attachments missing
- Oversize files (> `attachment_max_bytes`) and undecodable base64 are **logged
  and skipped** — the message itself still succeeds (never a 500). Grep logs for
  `attachment_filename` to see what was skipped and why (`too large`, base64
  decode failure, or other upload error).

## Reprocessing a single message

The webhook is the single entry point, so reprocessing = re-POSTing the original
provider payload.

1. **Get the original payload.** Retrieve the raw JSON from the provider's
   delivery log / dashboard (CloudMailin and Postmark both retain recent inbound
   payloads and offer "resend"/"retry"). This is the most reliable source.
2. **Re-POST it** with the same headers:
   ```bash
   curl -sS -X POST "$BASE_URL/api/internal/activities/inbound/email" \
     -H "Content-Type: application/json" \
     -H "X-Webhook-Secret: $WEBHOOK_SECRET" \
     -H "X-Workspace-Id: <workspace-uuid>" \
     -H "X-Organization-Id: <organization-uuid>" \
     --data @message.json
   ```
3. **Clear blockers first** if the original was rejected for a transient reason
   (rate limit / disabled sender) — see remediation above — otherwise the
   re-POST will be rejected the same way.

> **Idempotency caveat:** there is currently **no de-duplication on
> `message_id`**. Re-POSTing a message that already succeeded will create a
> *second* `activity`. Before reprocessing a message that may have partially
> succeeded, check the timeline / `/inbox` for an existing row and soft-delete
> the duplicate if one is created.

## Quick checks

```bash
# Forwarding address for a workspace
curl -sS "$BASE_URL/api/internal/workspaces/<ws-uuid>/forwarding-address" \
  -H "Authorization: Bearer <token>"

# Unmatched queue depth
curl -sS "$BASE_URL/api/internal/activities/unmatched?limit=1" \
  -H "Authorization: Bearer <token>" | jq .total
```
