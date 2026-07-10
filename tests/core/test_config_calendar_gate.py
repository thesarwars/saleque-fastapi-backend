"""Unit tests for the Google Calendar sync config gate — EPIC-19, STORY-072, T5.

`google_calendar_enabled` mirrors the `slack_enabled` degrade-to-422 pattern:
it must be False unless the (shared login) client id/secret AND the
calendar-specific redirect URI are all non-empty. Pure settings tests — no DB,
no network.
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings


def _make_settings(**overrides: Any) -> Settings:
    """Construct Settings directly (bypasses get_settings()'s lru_cache, which
    may already be populated from a .env file in the test environment)."""
    return Settings(**overrides)


def test_google_calendar_disabled_by_default() -> None:
    """With no env/creds supplied, the gate must default to disabled."""
    s = _make_settings()
    assert s.google_oauth_client_id == ""
    assert s.google_oauth_client_secret == ""
    assert s.google_calendar_enabled is False


def test_google_calendar_disabled_when_creds_explicitly_empty() -> None:
    s = _make_settings(
        GOOGLE_OAUTH_CLIENT_ID="",
        GOOGLE_OAUTH_CLIENT_SECRET="",
        GOOGLE_CALENDAR_REDIRECT_URI="http://localhost:8000/api/internal/calendar/google/callback",
    )
    assert s.google_calendar_enabled is False


def test_google_calendar_disabled_when_only_client_id_set() -> None:
    s = _make_settings(GOOGLE_OAUTH_CLIENT_ID="client-123")
    assert s.google_calendar_enabled is False


def test_google_calendar_disabled_when_only_client_id_and_secret_set() -> None:
    """client_id + secret alone are not enough — redirect URI is required too."""
    s = _make_settings(
        GOOGLE_OAUTH_CLIENT_ID="client-123",
        GOOGLE_OAUTH_CLIENT_SECRET="secret-456",
        GOOGLE_CALENDAR_REDIRECT_URI="",
    )
    assert s.google_calendar_enabled is False


def test_google_calendar_enabled_when_all_creds_set() -> None:
    s = _make_settings(
        GOOGLE_OAUTH_CLIENT_ID="client-123",
        GOOGLE_OAUTH_CLIENT_SECRET="secret-456",
        GOOGLE_CALENDAR_REDIRECT_URI="http://localhost:8000/api/internal/calendar/google/callback",
    )
    assert s.google_calendar_enabled is True


def test_google_calendar_redirect_uri_alias_and_default() -> None:
    """Env alias must be GOOGLE_CALENDAR_REDIRECT_URI; default is a sane
    localhost callback URL (mirrors google_oauth_redirect_uri's dev default)."""
    s = _make_settings()
    assert s.google_calendar_redirect_uri == (
        "http://localhost:8000/api/internal/calendar/google/callback"
    )
    s2 = _make_settings(GOOGLE_CALENDAR_REDIRECT_URI="https://example.com/cb")
    assert s2.google_calendar_redirect_uri == "https://example.com/cb"


def test_google_calendar_reuses_login_oauth_client_id_and_secret() -> None:
    """google_calendar_enabled must key off the SAME client_id/secret fields
    used for login OAuth (google_oauth_client_id/secret) — no separate
    calendar-only client id/secret setting should exist."""
    s = _make_settings(
        GOOGLE_OAUTH_CLIENT_ID="shared-client",
        GOOGLE_OAUTH_CLIENT_SECRET="shared-secret",
    )
    assert s.google_calendar_enabled is True
    assert not hasattr(s, "google_calendar_client_id")
    assert not hasattr(s, "google_calendar_client_secret")
