"""Google Calendar API client — EPIC-19, STORY-072 (T6).

Injectable wrapper around the Google OAuth token endpoints and the Google
Calendar v3 Events API.  Pass an ``http_client`` (``httpx.AsyncClient``) at
construction time to inject a mock transport for tests without touching the
network.  When omitted, each request creates an ephemeral client.

This is a NEW, calendar-specific client — it does NOT extend or reuse the
login ``GoogleOAuthClient`` (``app/integrations/google_oauth.py``), which
handles a different scope (``openid email profile``) and a different
redirect URI.  It reuses only the shared OAuth app credentials
(``google_oauth_client_id`` / ``google_oauth_client_secret``) via
``get_settings()``.

Security (H2): tokens are NEVER logged on any path, including the 401 /
auth-error path.  The only thing ever logged is non-sensitive request
metadata (HTTP method, endpoint path with the query string stripped, and the
response status code) at DEBUG level.  Request/response bodies, headers,
``access_token``, ``refresh_token``, and authorization ``code`` are never
written to logs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx

from app.core.config import get_settings

GOOGLE_AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"

# STORY-072 AC: two-way sync of task-linked events only (not the full
# calendar), so the client requests the narrowest event-management scope.
GOOGLE_CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Typed errors
# ---------------------------------------------------------------------------


class GoogleCalendarError(Exception):
    """Base error for any non-2xx response from Google's OAuth or Calendar API."""


class GoogleCalendarAuthError(GoogleCalendarError):
    """Raised when Google returns 401 (invalid, expired, or revoked credentials).

    Callers (T10's inbound sync sweep in particular) key auto-disconnect
    behaviour on this specific error type.
    """


class GoogleCalendarSyncTokenExpiredError(GoogleCalendarError):
    """Raised when ``events.list`` returns 410 GONE for an invalidated syncToken.

    Signals the caller that incremental sync is no longer possible and a full
    resync (retry ``list_changes`` with ``sync_token=None``) is required.
    """


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GoogleCalendarTokens:
    """OAuth token set returned by ``exchange_code`` / ``refresh_access_token``.

    ``refresh_token`` is often absent on a refresh response (Google only
    issues it on the very first consent-granting exchange, or when
    ``prompt=consent`` forces re-consent) — callers must fall back to the
    previously stored refresh token when this is ``None``.
    """

    access_token: str
    refresh_token: str | None
    expires_at: datetime | None
    scope: str | None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class GoogleCalendarClient:
    """Async HTTP client wrapper for Google OAuth + the Calendar v3 Events API.

    Pass a pre-configured ``http_client`` (e.g. one with a mock transport) for
    unit tests, or omit it to let each request create its own ephemeral
    client.

    Tokens are NEVER logged.

    Parameters
    ----------
    client_id     : Google OAuth client ID (shared with login OAuth).
    client_secret : Google OAuth client secret (shared with login OAuth).
    redirect_uri  : Calendar-specific OAuth redirect URI (distinct from the
                    login callback route).
    http_client   : Optional pre-built ``httpx.AsyncClient`` for dependency
                    injection in tests.  The caller owns its lifecycle — this
                    class never closes an injected client.
    """

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._http_client = http_client

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _log(self, method: str, url: str, status_code: int) -> None:
        """Log only non-sensitive request metadata — never bodies/headers/tokens."""
        path = urlsplit(url).path
        logger.debug(
            "google_calendar: request method=%s path=%s status=%s",
            method,
            path,
            status_code,
        )

    async def _send(
        self,
        method: str,
        url: str,
        *,
        access_token: str | None = None,
        json: Any = None,
        data: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Execute an HTTP request and return the raw response.

        Uses the injected client when available; otherwise creates an
        ephemeral ``httpx.AsyncClient`` for this call alone.  Does NOT raise
        on non-2xx — callers interpret the status code themselves so that
        401 and (for ``list_changes``) 410 can be mapped to typed errors.
        """
        headers: dict[str, str] = {}
        if access_token is not None:
            headers["Authorization"] = f"Bearer {access_token}"
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        if self._http_client is not None:
            # Caller owns the lifecycle; do NOT close it here.
            response = await self._http_client.request(
                method, url, json=json, data=data, params=params, headers=headers
            )
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.request(
                    method, url, json=json, data=data, params=params, headers=headers
                )
        self._log(method, url, response.status_code)
        return response

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        if response.status_code == 401:
            raise GoogleCalendarAuthError(
                f"Google Calendar request failed with status {response.status_code}"
            )
        raise GoogleCalendarError(
            f"Google Calendar request failed with status {response.status_code}"
        )

    def _parse_token_response(self, response: httpx.Response) -> GoogleCalendarTokens:
        self._raise_for_status(response)
        data: dict[str, Any] = response.json()
        expires_in = data.get("expires_in")
        expires_at = (
            datetime.now(UTC) + timedelta(seconds=int(expires_in))
            if expires_in is not None
            else None
        )
        return GoogleCalendarTokens(
            access_token=str(data["access_token"]),
            refresh_token=data.get("refresh_token"),
            expires_at=expires_at,
            scope=data.get("scope"),
        )

    def _events_url(self, calendar_id: str, event_id: str | None = None) -> str:
        base = f"{GOOGLE_CALENDAR_API_BASE}/calendars/{quote(calendar_id, safe='')}/events"
        if event_id is not None:
            return f"{base}/{quote(event_id, safe='')}"
        return base

    @staticmethod
    def _format_rfc3339(value: datetime) -> str:
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")

    # ------------------------------------------------------------------
    # OAuth
    # ------------------------------------------------------------------

    def build_authorization_url(self, state: str) -> str:
        """Build the Google consent-screen URL for the calendar OAuth flow."""
        params = {
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "scope": GOOGLE_CALENDAR_SCOPE,
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{GOOGLE_AUTHORIZATION_URL}?{urlencode(params)}"

    async def exchange_code(self, code: str) -> GoogleCalendarTokens:
        """Exchange an OAuth authorization code for a token set.

        Tokens are NEVER logged — only request metadata (method/path/status).
        """
        response = await self._send(
            "POST",
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "redirect_uri": self._redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        return self._parse_token_response(response)

    async def refresh_access_token(self, refresh_token: str) -> GoogleCalendarTokens:
        """Exchange a refresh token for a new access token.

        Google frequently omits ``refresh_token`` on the response — callers
        must retain the previous refresh token when this returns ``None``.
        Tokens are NEVER logged.
        """
        response = await self._send(
            "POST",
            GOOGLE_TOKEN_URL,
            data={
                "refresh_token": refresh_token,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "grant_type": "refresh_token",
            },
        )
        return self._parse_token_response(response)

    async def revoke(self, token: str) -> None:
        """Best-effort token revocation via Google's revoke endpoint.

        All errors are swallowed and logged at WARNING — callers must never
        fail on revocation failures.  Tokens are NEVER logged.
        """
        try:
            response = await self._send(
                "POST",
                GOOGLE_REVOKE_URL,
                data={"token": token},
            )
            if response.status_code >= 400:
                logger.warning(
                    "google_calendar: token revocation request returned non-2xx status=%s",
                    response.status_code,
                )
        except Exception:
            logger.warning("google_calendar: token revocation request failed (swallowed)")

    # ------------------------------------------------------------------
    # Calendar Events API
    # ------------------------------------------------------------------

    async def insert_event(
        self, access_token: str, calendar_id: str, event: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a new event on ``calendar_id``. Returns the Google event resource."""
        response = await self._send(
            "POST", self._events_url(calendar_id), access_token=access_token, json=event
        )
        self._raise_for_status(response)
        result: dict[str, Any] = response.json()
        return result

    async def update_event(
        self,
        access_token: str,
        calendar_id: str,
        event_id: str,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        """Replace an existing event. Returns the updated Google event resource."""
        response = await self._send(
            "PUT",
            self._events_url(calendar_id, event_id),
            access_token=access_token,
            json=event,
        )
        self._raise_for_status(response)
        result: dict[str, Any] = response.json()
        return result

    async def delete_event(self, access_token: str, calendar_id: str, event_id: str) -> None:
        """Delete an event by ID."""
        response = await self._send(
            "DELETE", self._events_url(calendar_id, event_id), access_token=access_token
        )
        self._raise_for_status(response)

    async def list_changes(
        self,
        access_token: str,
        calendar_id: str,
        *,
        sync_token: str | None = None,
        updated_min: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Incrementally list event changes since ``sync_token`` (or ``updated_min``).

        Follows Google's pagination (``nextPageToken``) internally and
        returns the full accumulated ``events`` list plus the final
        ``nextSyncToken`` to persist for the next incremental call.

        Raises
        ------
        GoogleCalendarSyncTokenExpiredError
            Google returned 410 GONE — the stored ``sync_token`` is no longer
            valid.  Callers must perform a full resync (retry with
            ``sync_token=None``, optionally seeded via ``updated_min``).
        GoogleCalendarAuthError
            Google returned 401 (invalid/expired/revoked credentials).
        GoogleCalendarError
            Any other non-2xx response.
        """
        events: list[dict[str, Any]] = []
        next_sync_token: str | None = None
        page_token: str | None = None

        while True:
            params: dict[str, str] = {"singleEvents": "true", "maxResults": "250"}
            if page_token:
                # Google: syncToken/updatedMin must NOT be resent alongside pageToken.
                params["pageToken"] = page_token
            elif sync_token:
                params["syncToken"] = sync_token
            elif updated_min is not None:
                params["updatedMin"] = self._format_rfc3339(updated_min)

            response = await self._send(
                "GET", self._events_url(calendar_id), access_token=access_token, params=params
            )
            if response.status_code == 410:
                raise GoogleCalendarSyncTokenExpiredError(
                    "Google Calendar sync token is no longer valid; a full resync is required"
                )
            self._raise_for_status(response)

            data: dict[str, Any] = response.json()
            events.extend(data.get("items", []))
            if "nextSyncToken" in data:
                next_sync_token = data["nextSyncToken"]
            page_token = data.get("nextPageToken")
            if not page_token:
                break

        return events, next_sync_token


def get_google_calendar_client(
    *, http_client: httpx.AsyncClient | None = None
) -> GoogleCalendarClient:
    """Factory that builds a ``GoogleCalendarClient`` from application settings.

    Reuses the shared login OAuth app credentials
    (``google_oauth_client_id`` / ``google_oauth_client_secret``) plus the
    calendar-specific ``google_calendar_redirect_uri``.  Raises ``ValueError``
    when Google Calendar sync is not configured — callers must gate on
    ``settings.google_calendar_enabled`` (422) before invoking this factory.
    """
    settings = get_settings()
    if not settings.google_calendar_enabled:
        raise ValueError("Google Calendar sync is not configured")
    return GoogleCalendarClient(
        client_id=settings.google_oauth_client_id,
        client_secret=settings.google_oauth_client_secret,
        redirect_uri=settings.google_calendar_redirect_uri,
        http_client=http_client,
    )
