"""Workspace-level Slack notification channel — EPIC-24, STORY-075 (T5).

Formats deal-event payloads into Slack Block Kit messages and delivers them
to a workspace Slack channel via SlackClient.post_message.

This is a workspace-scoped delivery function, distinct from the per-user
``deliver(notification, recipient_ctx)`` pattern used by the in_app / email /
push / sms channels.  It is invoked by ``SlackAdapter.notify`` rather than
by the per-user fan-out worker.

Tokens are NEVER logged.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.config import get_settings
from app.integrations.slack_client import SlackClient

logger = logging.getLogger(__name__)

_EVENT_LABELS: dict[str, str] = {
    "deal.stage_changed": "Deal Stage Changed",
    "deal.won": "Deal Won",
    "deal.lost": "Deal Lost",
}


def _build_blocks(event_kind: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Construct Slack Block Kit blocks for a deal domain event.

    Produces a header block with the event title followed by a section block
    containing up to 10 mrkdwn field items built from the payload dict.

    Parameters
    ----------
    event_kind : Deal event kind (e.g. ``'deal.stage_changed'``).
    payload    : Event metadata (deal name, stage, amount, etc.).
    """
    title = _EVENT_LABELS.get(event_kind, event_kind.replace(".", " ").title())

    fields: list[dict[str, str]] = [
        {
            "type": "mrkdwn",
            "text": f"*{str(k).replace('_', ' ').title()}:* {v}",
        }
        for k, v in payload.items()
        if v is not None and str(v).strip()
    ]

    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": title},
        },
    ]

    if fields:
        # Slack caps section.fields at 10 items.
        blocks.append({"type": "section", "fields": fields[:10]})
    else:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "_No additional details_"},
            }
        )

    return blocks


async def deliver_workspace(
    *,
    bot_token: str,
    channel_id: str,
    event_kind: str,
    payload: dict[str, Any],
    slack_client: SlackClient | None = None,
) -> None:
    """Format a deal event as Block Kit and post it to a Slack channel.

    Parameters
    ----------
    bot_token    : Slack bot OAuth token (``xoxb-...``).  NEVER logged.
    channel_id   : Target Slack channel ID (e.g. ``C0123456789``).
    event_kind   : Deal event kind key (e.g. ``'deal.stage_changed'``).
    payload      : Event metadata dict forwarded from the domain event.
    slack_client : Injectable SlackClient for tests.  When omitted, a default
                   instance is constructed from app settings.

    Raises
    ------
    SlackAPIError         : Slack returned ``ok: false``.
    httpx.HTTPStatusError : Network or proxy error.

    Notes
    -----
    Errors propagate to the caller (``SlackAdapter.notify``) which is
    responsible for catching and swallowing them so that notification failures
    never interrupt the main request path.
    """
    if slack_client is None:
        settings = get_settings()
        slack_client = SlackClient(
            client_id=settings.slack_client_id,
            client_secret=settings.slack_client_secret,
        )

    blocks = _build_blocks(event_kind, payload)
    fallback_text = _EVENT_LABELS.get(event_kind, event_kind)

    await slack_client.post_message(
        bot_token=bot_token,
        channel_id=channel_id,
        blocks=blocks,
        text=fallback_text,
    )

    logger.info(
        "slack channel: posted event=%s to channel=%s",
        event_kind,
        channel_id,
    )
