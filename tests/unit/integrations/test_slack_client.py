"""Unit tests for SlackClient — EPIC-24, STORY-075.

Test inventory
--------------
 1.  test_exchange_code_ok_true_returns_response  — ok:true → parsed dict returned.
 2.  test_exchange_code_ok_false_raises_error     — ok:false → SlackAPIError raised.
 3.  test_exchange_code_posts_to_correct_url      — POST target is oauth.v2.access.
 4.  test_post_message_ok_true_returns_response   — ok:true → parsed dict returned.
 5.  test_post_message_ok_false_raises_error      — ok:false → SlackAPIError raised.
 6.  test_post_message_sends_bearer_auth          — Authorization header contains 'Bearer <token>'.
 7.  test_revoke_swallows_network_error           — revoke() catches all exceptions, never raises.
 8.  test_revoke_swallows_slack_api_error         — revoke() catches SlackAPIError, never raises.
 9.  test_exchange_code_token_not_logged          — exchange_code never logs the returned token.
10.  test_post_message_token_not_logged           — post_message never logs the bot token.
11.  test_injected_client_used_for_exchange_code  — http_client param used instead of new client.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.integrations.slack_client import SlackAPIError, SlackClient

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SLACK_OAUTH_URL = "https://slack.com/api/oauth.v2.access"
_SLACK_POST_URL = "https://slack.com/api/chat.postMessage"
_SLACK_REVOKE_URL = "https://slack.com/api/auth.revoke"


def _make_client(
    *,
    client_id: str = "test-client-id",
    client_secret: str = "test-client-secret",
) -> SlackClient:
    return SlackClient(client_id=client_id, client_secret=client_secret)


def _exchange_ok_response() -> dict[str, Any]:
    return {
        "ok": True,
        "access_token": "xoxb-test-bot-token",
        "team": {"id": "T0123456789", "name": "TestTeam"},
        "scope": "chat:write,channels:read",
        "bot_user_id": "U0123456789",
    }


# ===========================================================================
# exchange_code
# ===========================================================================


class TestExchangeCode:
    @pytest.mark.asyncio
    async def test_exchange_code_ok_true_returns_response(self) -> None:
        client = _make_client()
        response_data = _exchange_ok_response()
        with patch.object(client, "_post", new=AsyncMock(return_value=response_data)):
            result = await client.exchange_code(
                code="auth-code", redirect_uri="http://localhost/callback"
            )
        assert result["ok"] is True
        assert result["access_token"] == "xoxb-test-bot-token"
        assert result["team"]["name"] == "TestTeam"

    @pytest.mark.asyncio
    async def test_exchange_code_ok_false_raises_error(self) -> None:
        client = _make_client()
        with patch.object(
            client, "_post", new=AsyncMock(return_value={"ok": False, "error": "invalid_code"})
        ), pytest.raises(SlackAPIError) as exc_info:
            await client.exchange_code(
                code="bad-code", redirect_uri="http://localhost/callback"
            )
        assert exc_info.value.error == "invalid_code"
        assert "invalid_code" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_exchange_code_posts_to_oauth_url(self) -> None:
        client = _make_client()
        captured_url: list[str] = []

        async def _capture_post(url: str, **kwargs: Any) -> dict[str, Any]:
            captured_url.append(url)
            return _exchange_ok_response()

        with patch.object(client, "_post", new=_capture_post):
            await client.exchange_code(code="code", redirect_uri="http://localhost/cb")

        assert len(captured_url) == 1
        assert captured_url[0] == _SLACK_OAUTH_URL

    @pytest.mark.asyncio
    async def test_exchange_code_sends_client_credentials(self) -> None:
        client = _make_client(client_id="MY_CLIENT_ID", client_secret="MY_SECRET")
        captured_data: list[dict[str, Any]] = []

        async def _capture_post(url: str, **kwargs: Any) -> dict[str, Any]:
            if "data" in kwargs:
                captured_data.append(kwargs["data"])
            return _exchange_ok_response()

        with patch.object(client, "_post", new=_capture_post):
            await client.exchange_code(code="code", redirect_uri="http://localhost/cb")

        assert captured_data
        data = captured_data[0]
        assert data["client_id"] == "MY_CLIENT_ID"
        assert data["client_secret"] == "MY_SECRET"
        assert data["code"] == "code"


# ===========================================================================
# post_message
# ===========================================================================


class TestPostMessage:
    @pytest.mark.asyncio
    async def test_post_message_ok_true_returns_response(self) -> None:
        client = _make_client()
        response_data = {"ok": True, "ts": "12345.67890", "channel": "C0123"}
        with patch.object(client, "_post", new=AsyncMock(return_value=response_data)):
            result = await client.post_message(
                bot_token="xoxb-token",
                channel_id="C0123",
                blocks=[{"type": "header", "text": {"type": "plain_text", "text": "Test"}}],
                text="Test message",
            )
        assert result["ok"] is True
        assert result["ts"] == "12345.67890"

    @pytest.mark.asyncio
    async def test_post_message_ok_false_raises_error(self) -> None:
        client = _make_client()
        with patch.object(
            client,
            "_post",
            new=AsyncMock(return_value={"ok": False, "error": "channel_not_found"}),
        ), pytest.raises(SlackAPIError) as exc_info:
            await client.post_message(
                bot_token="xoxb-token",
                channel_id="C_BAD",
                blocks=[],
                text="Test",
            )
        assert exc_info.value.error == "channel_not_found"

    @pytest.mark.asyncio
    async def test_post_message_sends_bearer_auth(self) -> None:
        client = _make_client()
        captured_headers: list[dict[str, str]] = []

        async def _capture_post(url: str, **kwargs: Any) -> dict[str, Any]:
            if "headers" in kwargs:
                captured_headers.append(kwargs["headers"])
            return {"ok": True}

        with patch.object(client, "_post", new=_capture_post):
            await client.post_message(
                bot_token="xoxb-my-secret-bot-token",
                channel_id="C123",
                blocks=[],
                text="Test",
            )

        assert captured_headers
        auth_header = captured_headers[0].get("Authorization", "")
        assert auth_header == "Bearer xoxb-my-secret-bot-token"


# ===========================================================================
# revoke
# ===========================================================================


class TestRevoke:
    @pytest.mark.asyncio
    async def test_revoke_swallows_network_error(self) -> None:
        client = _make_client()
        with patch.object(
            client, "_post", new=AsyncMock(side_effect=ConnectionError("timeout"))
        ):
            # Must not raise
            await client.revoke("xoxb-some-token")

    @pytest.mark.asyncio
    async def test_revoke_swallows_slack_api_error(self) -> None:
        client = _make_client()
        # Even if _post raises SlackAPIError, revoke should swallow it
        with patch.object(
            client,
            "_post",
            new=AsyncMock(side_effect=SlackAPIError("token_revoked")),
        ):
            # Must not raise
            await client.revoke("xoxb-some-token")

    @pytest.mark.asyncio
    async def test_revoke_success_returns_none(self) -> None:
        client = _make_client()
        with patch.object(
            client, "_post", new=AsyncMock(return_value={"ok": True, "revoked": True})
        ):
            result = await client.revoke("xoxb-some-token")
        assert result is None


# ===========================================================================
# Token never appears in logs
# ===========================================================================


class TestTokensNeverLogged:
    @pytest.mark.asyncio
    async def test_exchange_code_token_not_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        client = _make_client()
        secret_token = "xoxb-ultra-secret-token-do-not-log"
        response_data = {
            "ok": True,
            "access_token": secret_token,
            "team": {"id": "T1", "name": "T"},
            "scope": "",
        }
        with (
            patch.object(client, "_post", new=AsyncMock(return_value=response_data)),
            caplog.at_level(logging.DEBUG),
        ):
            await client.exchange_code(code="code", redirect_uri="http://localhost/cb")

        for record in caplog.records:
            assert secret_token not in record.getMessage()

    @pytest.mark.asyncio
    async def test_post_message_token_not_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        client = _make_client()
        secret_token = "xoxb-bot-secret-never-log"
        with (
            patch.object(
                client, "_post", new=AsyncMock(return_value={"ok": True})
            ),
            caplog.at_level(logging.DEBUG),
        ):
            await client.post_message(
                bot_token=secret_token,
                channel_id="C123",
                blocks=[],
                text="test",
            )

        for record in caplog.records:
            assert secret_token not in record.getMessage()

    @pytest.mark.asyncio
    async def test_revoke_failure_token_not_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        client = _make_client()
        secret_token = "xoxb-revoked-token-never-log"
        with (
            patch.object(
                client, "_post", new=AsyncMock(side_effect=RuntimeError("net err"))
            ),
            caplog.at_level(logging.WARNING),
        ):
            await client.revoke(secret_token)

        for record in caplog.records:
            assert secret_token not in record.getMessage()

    @pytest.mark.asyncio
    async def test_injected_client_used_for_exchange_code(self) -> None:
        """http_client param is used instead of creating a new client."""
        mock_http_response = MagicMock()
        mock_http_response.raise_for_status = MagicMock()
        mock_http_response.json = MagicMock(
            return_value={
                "ok": True,
                "access_token": "xoxb-injected",
                "team": {"id": "T9", "name": "Injected"},
                "scope": "chat:write",
            }
        )
        mock_http_client = AsyncMock()
        mock_http_client.post = AsyncMock(return_value=mock_http_response)


        # SlackClient._post uses self._http_client when not None
        client = SlackClient(
            client_id="cid",
            client_secret="csec",
            http_client=mock_http_client,
        )
        result = await client.exchange_code(code="code", redirect_uri="http://localhost/cb")
        assert result["ok"] is True
        mock_http_client.post.assert_awaited_once()
