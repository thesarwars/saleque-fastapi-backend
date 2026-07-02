"""Unit tests for GoogleCalendarClient — EPIC-19, STORY-072 (T6).

All network calls are mocked via ``httpx.MockTransport`` injected as
``http_client`` — NO real network, NO DB.

Test inventory
---------------
 1.  Authorization URL contains scope/access_type/prompt/client_id/redirect_uri/state.
 2.  exchange_code parses tokens from a mocked 200 + posts to the token URL.
 3.  refresh_access_token parses tokens from a mocked 200 + posts to the token URL.
 4.  insert_event POSTs to the correct calendar events endpoint and parses the response.
 5.  update_event PUTs to the correct event endpoint and parses the response.
 6.  delete_event DELETEs the correct event endpoint and returns None.
 7.  list_changes with sync_token sends syncToken and follows pagination.
 8.  list_changes with updated_min (no sync_token) sends updatedMin.
 9.  list_changes 410 raises GoogleCalendarSyncTokenExpiredError.
10.  401 on token/refresh/CRUD/list raises GoogleCalendarAuthError.
11.  Other 4xx/5xx raise GoogleCalendarError (not the auth subclass).
12.  revoke() is best-effort: swallows network errors and non-2xx responses.
13.  H2 log-capture: no secret token/refresh_token/code value ever appears in
     captured logs across exchange/refresh/insert/update/delete/revoke/401.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.integrations.google_calendar import (
    GOOGLE_CALENDAR_SCOPE,
    GoogleCalendarAuthError,
    GoogleCalendarClient,
    GoogleCalendarError,
    GoogleCalendarSyncTokenExpiredError,
    GoogleCalendarTokens,
)

_CLIENT_ID = "test-client-id"
_CLIENT_SECRET = "test-client-secret"
_REDIRECT_URI = "http://localhost:8000/api/internal/calendar/google/callback"


def _make_client(
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
) -> tuple[GoogleCalendarClient, list[httpx.Request]]:
    """Build a GoogleCalendarClient with a MockTransport-backed http_client.

    Returns (client, captured_requests) so tests can assert on method/URL.
    """
    captured: list[httpx.Request] = []

    def _default_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    _handler = handler or _default_handler

    def _wrapped(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _handler(request)

    transport = httpx.MockTransport(_wrapped)
    http_client = httpx.AsyncClient(transport=transport)
    client = GoogleCalendarClient(
        client_id=_CLIENT_ID,
        client_secret=_CLIENT_SECRET,
        redirect_uri=_REDIRECT_URI,
        http_client=http_client,
    )
    return client, captured


def _token_response(
    *,
    access_token: str = "at-secret-abc123",
    refresh_token: str | None = "rt-secret-xyz789",
    expires_in: int | None = 3600,
    scope: str = GOOGLE_CALENDAR_SCOPE,
) -> httpx.Response:
    body: dict[str, Any] = {"access_token": access_token, "scope": scope}
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    if expires_in is not None:
        body["expires_in"] = expires_in
    return httpx.Response(200, json=body)


# ===========================================================================
# build_authorization_url
# ===========================================================================


class TestBuildAuthorizationUrl:
    def test_contains_required_params(self) -> None:
        client, _ = _make_client()
        url = client.build_authorization_url("state-token-123")

        assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert f"client_id={_CLIENT_ID}" in url
        encoded_redirect = (
            "redirect_uri=http%3A%2F%2Flocalhost%3A8000%2Fapi%2Finternal"
            "%2Fcalendar%2Fgoogle%2Fcallback"
        )
        assert encoded_redirect in url
        assert "state=state-token-123" in url
        assert "access_type=offline" in url
        assert "prompt=consent" in url
        assert "scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fcalendar.events" in url


# ===========================================================================
# exchange_code / refresh_access_token
# ===========================================================================


class TestExchangeCode:
    @pytest.mark.asyncio
    async def test_parses_tokens_from_200(self) -> None:
        client, captured = _make_client(lambda req: _token_response())
        tokens = await client.exchange_code("auth-code-123")

        assert isinstance(tokens, GoogleCalendarTokens)
        assert tokens.access_token == "at-secret-abc123"
        assert tokens.refresh_token == "rt-secret-xyz789"
        assert tokens.scope == GOOGLE_CALENDAR_SCOPE
        assert tokens.expires_at is not None
        assert tokens.expires_at > datetime.now(UTC)

        assert len(captured) == 1
        assert captured[0].method == "POST"
        assert str(captured[0].url) == "https://oauth2.googleapis.com/token"

    @pytest.mark.asyncio
    async def test_posts_form_encoded_body_with_code(self) -> None:
        seen: dict[str, Any] = {}

        def handler(req: httpx.Request) -> httpx.Response:
            seen["content"] = req.content.decode()
            return _token_response()

        client, _ = _make_client(handler)
        await client.exchange_code("my-auth-code")

        assert "code=my-auth-code" in seen["content"]
        assert f"client_id={_CLIENT_ID}" in seen["content"]


class TestRefreshAccessToken:
    @pytest.mark.asyncio
    async def test_parses_tokens_from_200(self) -> None:
        client, captured = _make_client(
            lambda req: _token_response(refresh_token=None)
        )
        tokens = await client.refresh_access_token("rt-secret-xyz789")

        assert tokens.access_token == "at-secret-abc123"
        assert tokens.refresh_token is None  # Google often omits it on refresh
        assert captured[0].method == "POST"
        assert str(captured[0].url) == "https://oauth2.googleapis.com/token"

    @pytest.mark.asyncio
    async def test_sends_refresh_token_grant(self) -> None:
        seen: dict[str, Any] = {}

        def handler(req: httpx.Request) -> httpx.Response:
            seen["content"] = req.content.decode()
            return _token_response()

        client, _ = _make_client(handler)
        await client.refresh_access_token("rt-secret-xyz789")

        assert "grant_type=refresh_token" in seen["content"]
        assert "refresh_token=rt-secret-xyz789" in seen["content"]


# ===========================================================================
# insert_event / update_event / delete_event
# ===========================================================================


class TestInsertEvent:
    @pytest.mark.asyncio
    async def test_posts_to_events_endpoint_and_parses_response(self) -> None:
        client, captured = _make_client(
            lambda req: httpx.Response(
                200, json={"id": "evt-1", "status": "confirmed", "summary": "Call client"}
            )
        )
        event = await client.insert_event(
            "at-secret", "primary", {"summary": "Call client"}
        )

        assert event["id"] == "evt-1"
        assert len(captured) == 1
        assert captured[0].method == "POST"
        assert str(captured[0].url) == "https://www.googleapis.com/calendar/v3/calendars/primary/events"
        assert captured[0].headers["Authorization"] == "Bearer at-secret"


class TestUpdateEvent:
    @pytest.mark.asyncio
    async def test_puts_to_event_endpoint_and_parses_response(self) -> None:
        client, captured = _make_client(
            lambda req: httpx.Response(200, json={"id": "evt-1", "summary": "Updated"})
        )
        event = await client.update_event(
            "at-secret", "primary", "evt-1", {"summary": "Updated"}
        )

        assert event["summary"] == "Updated"
        assert len(captured) == 1
        assert captured[0].method == "PUT"
        assert (
            str(captured[0].url)
            == "https://www.googleapis.com/calendar/v3/calendars/primary/events/evt-1"
        )


class TestDeleteEvent:
    @pytest.mark.asyncio
    async def test_deletes_event_and_returns_none(self) -> None:
        client, captured = _make_client(lambda req: httpx.Response(204))
        result = await client.delete_event("at-secret", "primary", "evt-1")

        assert result is None
        assert len(captured) == 1
        assert captured[0].method == "DELETE"
        assert (
            str(captured[0].url)
            == "https://www.googleapis.com/calendar/v3/calendars/primary/events/evt-1"
        )


# ===========================================================================
# list_changes
# ===========================================================================


class TestListChanges:
    @pytest.mark.asyncio
    async def test_sends_sync_token_when_provided(self) -> None:
        client, captured = _make_client(
            lambda req: httpx.Response(
                200, json={"items": [{"id": "evt-1"}], "nextSyncToken": "sync-tok-2"}
            )
        )
        events, next_sync_token = await client.list_changes(
            "at-secret", "primary", sync_token="sync-tok-1"
        )

        assert events == [{"id": "evt-1"}]
        assert next_sync_token == "sync-tok-2"
        assert len(captured) == 1
        assert captured[0].url.params["syncToken"] == "sync-tok-1"
        assert "updatedMin" not in captured[0].url.params

    @pytest.mark.asyncio
    async def test_sends_updated_min_when_no_sync_token(self) -> None:
        client, captured = _make_client(
            lambda req: httpx.Response(200, json={"items": [], "nextSyncToken": "sync-tok-new"})
        )
        updated_min = datetime(2026, 1, 1, tzinfo=UTC)
        events, next_sync_token = await client.list_changes(
            "primary-cal", "primary", updated_min=updated_min
        )
        events2 = events  # noqa: F841 keep name explicit for readability
        assert next_sync_token == "sync-tok-new"
        assert captured[0].url.params["updatedMin"] == "2026-01-01T00:00:00Z"
        assert "syncToken" not in captured[0].url.params

    @pytest.mark.asyncio
    async def test_follows_pagination_and_accumulates_events(self) -> None:
        pages = [
            httpx.Response(
                200, json={"items": [{"id": "evt-1"}], "nextPageToken": "page-2"}
            ),
            httpx.Response(
                200, json={"items": [{"id": "evt-2"}], "nextSyncToken": "sync-final"}
            ),
        ]
        call_count = {"n": 0}

        def handler(req: httpx.Request) -> httpx.Response:
            resp = pages[call_count["n"]]
            call_count["n"] += 1
            return resp

        client, captured = _make_client(handler)
        events, next_sync_token = await client.list_changes(
            "at-secret", "primary", sync_token="sync-tok-1"
        )

        assert events == [{"id": "evt-1"}, {"id": "evt-2"}]
        assert next_sync_token == "sync-final"
        assert len(captured) == 2
        # second page must carry pageToken, not syncToken
        assert captured[1].url.params["pageToken"] == "page-2"
        assert "syncToken" not in captured[1].url.params

    @pytest.mark.asyncio
    async def test_410_raises_sync_token_expired(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(410, json={"error": "gone"}))

        with pytest.raises(GoogleCalendarSyncTokenExpiredError):
            await client.list_changes("at-secret", "primary", sync_token="stale-token")


# ===========================================================================
# Error handling — 401 vs other non-2xx
# ===========================================================================


class TestErrorHandling:
    @pytest.mark.asyncio
    async def test_exchange_code_401_raises_auth_error(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(401, json={"error": "invalid_grant"}))
        with pytest.raises(GoogleCalendarAuthError):
            await client.exchange_code("bad-code")

    @pytest.mark.asyncio
    async def test_refresh_401_raises_auth_error(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(401, json={"error": "invalid_grant"}))
        with pytest.raises(GoogleCalendarAuthError):
            await client.refresh_access_token("bad-refresh-token")

    @pytest.mark.asyncio
    async def test_insert_event_401_raises_auth_error(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(401, json={"error": "unauthorized"}))
        with pytest.raises(GoogleCalendarAuthError):
            await client.insert_event("bad-token", "primary", {"summary": "x"})

    @pytest.mark.asyncio
    async def test_update_event_401_raises_auth_error(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(401, json={"error": "unauthorized"}))
        with pytest.raises(GoogleCalendarAuthError):
            await client.update_event("bad-token", "primary", "evt-1", {"summary": "x"})

    @pytest.mark.asyncio
    async def test_delete_event_401_raises_auth_error(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(401, json={"error": "unauthorized"}))
        with pytest.raises(GoogleCalendarAuthError):
            await client.delete_event("bad-token", "primary", "evt-1")

    @pytest.mark.asyncio
    async def test_list_changes_401_raises_auth_error(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(401, json={"error": "unauthorized"}))
        with pytest.raises(GoogleCalendarAuthError):
            await client.list_changes("bad-token", "primary")

    @pytest.mark.asyncio
    async def test_500_raises_generic_error_not_auth_error(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(500, text="server error"))
        with pytest.raises(GoogleCalendarError) as exc_info:
            await client.insert_event("at-secret", "primary", {"summary": "x"})
        assert not isinstance(exc_info.value, GoogleCalendarAuthError)

    @pytest.mark.asyncio
    async def test_400_raises_generic_error_not_auth_error(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(400, json={"error": "bad_request"}))
        with pytest.raises(GoogleCalendarError) as exc_info:
            await client.exchange_code("malformed-code")
        assert not isinstance(exc_info.value, GoogleCalendarAuthError)


# ===========================================================================
# revoke — best effort
# ===========================================================================


class TestRevoke:
    @pytest.mark.asyncio
    async def test_revoke_success_returns_none(self) -> None:
        client, captured = _make_client(lambda req: httpx.Response(200, json={}))
        result = await client.revoke("at-secret-to-revoke")
        assert result is None
        assert captured[0].method == "POST"
        assert str(captured[0].url) == "https://oauth2.googleapis.com/revoke"

    @pytest.mark.asyncio
    async def test_revoke_swallows_non_2xx(self) -> None:
        client, _ = _make_client(lambda req: httpx.Response(400, json={"error": "invalid_token"}))
        result = await client.revoke("already-revoked-token")
        assert result is None

    @pytest.mark.asyncio
    async def test_revoke_swallows_network_error(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        client, _ = _make_client(handler)
        result = await client.revoke("at-secret-to-revoke")
        assert result is None


# ===========================================================================
# H2 — tokens NEVER logged, on any path (including the 401 auth-error path)
# ===========================================================================


class TestTokensNeverLogged:
    @pytest.mark.asyncio
    async def test_no_secret_values_in_logs_across_all_operations(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # m6 fix — defensive: an earlier test elsewhere in the suite that
        # builds a FastAPI ``TestClient(create_app())`` triggers
        # ``app/core/events.py::lifespan`` -> ``run_migrations()``, and
        # Alembic's ``alembic/env.py`` calls
        # ``logging.config.fileConfig(..., disable_existing_loggers=True)``
        # (stdlib default) — which sets ``.disabled = True`` on EVERY logger
        # that already existed at that point (including this module's
        # ``app.integrations.google_calendar`` logger, created at import
        # time) for the REST OF THE PROCESS. A disabled logger silently
        # drops every record regardless of ``caplog``'s own level, which
        # would make the "no secret in logs" assertion below pass trivially
        # (zero records captured) rather than actually proving anything.
        # Force it back on — and propagating — before exercising the client,
        # scoped to this test only (restored in `finally`).
        target_logger = logging.getLogger("app.integrations.google_calendar")
        was_disabled = target_logger.disabled
        was_propagate = target_logger.propagate
        target_logger.disabled = False
        target_logger.propagate = True

        try:
            secret_access_token = "SECRET-ACCESS-TOKEN-do-not-log-9f8e7d"
            secret_refresh_token = "SECRET-REFRESH-TOKEN-do-not-log-1a2b3c"
            secret_code = "SECRET-AUTH-CODE-do-not-log-5x6y7z"

            def ok_token_handler(req: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "access_token": secret_access_token,
                        "refresh_token": secret_refresh_token,
                        "expires_in": 3600,
                        "scope": GOOGLE_CALENDAR_SCOPE,
                    },
                )

            client, _ = _make_client(ok_token_handler)

            with caplog.at_level(logging.DEBUG):
                await client.exchange_code(secret_code)
                await client.refresh_access_token(secret_refresh_token)

            # insert / update / delete with the secret access token as bearer auth
            client2, _ = _make_client(
                lambda req: httpx.Response(200, json={"id": "evt-1", "summary": "x"})
            )
            with caplog.at_level(logging.DEBUG):
                await client2.insert_event(secret_access_token, "primary", {"summary": "x"})
                await client2.update_event(
                    secret_access_token, "primary", "evt-1", {"summary": "x"}
                )

            client3, _ = _make_client(lambda req: httpx.Response(204))
            with caplog.at_level(logging.DEBUG):
                await client3.delete_event(secret_access_token, "primary", "evt-1")

            # revoke — both success and failure paths
            client4, _ = _make_client(lambda req: httpx.Response(200, json={}))
            with caplog.at_level(logging.DEBUG):
                await client4.revoke(secret_refresh_token)

            def error_revoke_handler(req: httpx.Request) -> httpx.Response:
                raise RuntimeError("network blip")

            client5, _ = _make_client(error_revoke_handler)
            with caplog.at_level(logging.DEBUG):
                await client5.revoke(secret_access_token)

            # 401 auth-error path — response body echoes back something
            # token-shaped; the client must still never log it.
            def unauthorized_handler(req: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    401,
                    json={
                        "error": "invalid_token",
                        "error_description": f"Token {secret_access_token} is expired",
                    },
                )

            client6, _ = _make_client(unauthorized_handler)
            with caplog.at_level(logging.DEBUG), pytest.raises(GoogleCalendarAuthError):
                await client6.insert_event(secret_access_token, "primary", {"summary": "x"})

            # m6 fix — a positive assertion that records were actually
            # captured, so the negative "no secret in logs" loop below
            # cannot pass vacuously against an empty caplog (e.g. if the
            # logger-disabled guard above were ever removed/broken again).
            assert len(caplog.records) > 0, (
                "no log records were captured at all — the negative "
                "no-secrets assertion below would be vacuous"
            )

            secrets = [secret_access_token, secret_refresh_token, secret_code]
            for record in caplog.records:
                message = record.getMessage()
                for secret in secrets:
                    assert secret not in message, (
                        f"secret leaked into logs: {secret!r} found in {message!r}"
                    )
        finally:
            target_logger.disabled = was_disabled
            target_logger.propagate = was_propagate
