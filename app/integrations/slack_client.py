"""Slack Web API HTTP client — EPIC-24, STORY-075 (T5).

Injectable wrapper around the Slack OAuth and Web API endpoints.  Pass an
``http_client`` (httpx.AsyncClient) at construction time to inject a mock
transport for tests without touching the network.  When omitted, each method
creates an ephemeral client.

Tokens are NEVER logged.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

_SLACK_OAUTH_URL = "https://slack.com/api/oauth.v2.access"
_SLACK_POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"
_SLACK_REVOKE_URL = "https://slack.com/api/auth.revoke"

logger = logging.getLogger(__name__)


class SlackAPIError(Exception):
    """Raised when the Slack API returns ``ok: false``."""

    def __init__(self, error: str) -> None:
        self.error = error
        super().__init__(f"Slack API error: {error}")


class SlackClient:
    """Async HTTP client wrapper for the Slack Web API.

    Pass a pre-configured ``http_client`` (e.g. one with a mock transport) for
    unit tests, or omit it to let each method create its own ephemeral client.

    Tokens are NEVER logged.

    Parameters
    ----------
    client_id     : Slack app client ID (used only in ``exchange_code``).
    client_secret : Slack app client secret (used only in ``exchange_code``).
    http_client   : Optional pre-built httpx.AsyncClient for dependency
                    injection in tests.  The caller owns its lifecycle — this
                    class never closes an injected client.
    """

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._http_client = http_client

    # ------------------------------------------------------------------
    # Internal helper
    # ------------------------------------------------------------------

    async def _post(
        self,
        url: str,
        *,
        data: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Execute a POST request and return the parsed JSON body.

        Uses the injected client when available; otherwise creates an ephemeral
        httpx.AsyncClient for this call alone.  Raises httpx.HTTPStatusError
        on HTTP-level failures (4xx/5xx).
        """
        _headers = headers or {}
        if self._http_client is not None:
            # Caller owns the lifecycle; do NOT close it here.
            response = await self._http_client.post(
                url, data=data, json=json, headers=_headers
            )
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(
                    url, data=data, json=json, headers=_headers
                )
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def exchange_code(self, code: str, redirect_uri: str) -> dict[str, Any]:
        """Exchange an OAuth authorization code for workspace credentials.

        POSTs to https://slack.com/api/oauth.v2.access with form-encoded body.
        Returns the parsed response dict on success.

        Raises
        ------
        SlackAPIError : Slack returned ``ok: false`` (e.g. ``invalid_code``).
        httpx.HTTPStatusError : Network or proxy error.

        Notes
        -----
        Tokens are NEVER logged — do not add log statements that include the
        response body.
        """
        result = await self._post(
            _SLACK_OAUTH_URL,
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
        )
        if not result.get("ok"):
            raise SlackAPIError(str(result.get("error", "unknown")))
        return result

    async def post_message(
        self,
        bot_token: str,
        channel_id: str,
        blocks: list[dict[str, Any]],
        text: str,
    ) -> dict[str, Any]:
        """Post a Block Kit message to a Slack channel.

        Parameters
        ----------
        bot_token  : Slack bot OAuth token (``xoxb-...``).  NEVER logged.
        channel_id : Target channel ID (e.g. ``C0123456789``).
        blocks     : Block Kit layout blocks list.
        text       : Fallback plain-text shown in push notifications and
                     accessibility contexts.

        Raises
        ------
        SlackAPIError : Slack returned ``ok: false``.
        httpx.HTTPStatusError : Network or proxy error.
        """
        result = await self._post(
            _SLACK_POST_MESSAGE_URL,
            json={
                "channel": channel_id,
                "blocks": blocks,
                "text": text,
            },
            headers={"Authorization": f"Bearer {bot_token}"},
        )
        if not result.get("ok"):
            raise SlackAPIError(str(result.get("error", "unknown")))
        return result

    async def revoke(self, bot_token: str) -> None:
        """Best-effort token revocation via auth.revoke.

        All errors are swallowed and logged at WARNING — callers must never
        fail on revocation failures.  Tokens are NEVER logged.

        Parameters
        ----------
        bot_token : Slack bot OAuth token to revoke.  NEVER logged.
        """
        try:
            await self._post(
                _SLACK_REVOKE_URL,
                headers={"Authorization": f"Bearer {bot_token}"},
            )
        except Exception:
            logger.warning("slack_client: token revocation request failed (swallowed)")


def get_slack_client(
    *,
    client_id: str,
    client_secret: str,
    http_client: httpx.AsyncClient | None = None,
) -> SlackClient:
    """Factory that returns a SlackClient; raises if credentials are absent.

    Parameters
    ----------
    client_id     : Slack app client ID.
    client_secret : Slack app client secret.
    http_client   : Optional injected httpx.AsyncClient for testing.
    """
    if not client_id or not client_secret:
        raise ValueError("Slack OAuth credentials are not configured")
    return SlackClient(
        client_id=client_id,
        client_secret=client_secret,
        http_client=http_client,
    )
