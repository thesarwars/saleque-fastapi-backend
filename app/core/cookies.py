"""HTTP cookie helpers for auth refresh tokens."""

from __future__ import annotations

REFRESH_COOKIE_NAME = "__Host-refresh"
REFRESH_COOKIE_PATH = "/api/internal/auth"


def build_refresh_cookie_value(session_id: str, raw_token: str) -> str:
    return f"{session_id}.{raw_token}"


def parse_refresh_cookie_value(value: str) -> tuple[str, str]:
    session_id, _, raw_token = value.partition(".")
    if not session_id or not raw_token:
        raise ValueError("Invalid refresh cookie format")
    return session_id, raw_token


def refresh_cookie_kwargs(*, max_age_seconds: int, secure: bool = True) -> dict[str, object]:
    return {
        "key": REFRESH_COOKIE_NAME,
        "httponly": True,
        "secure": secure,
        "samesite": "strict",
        "path": REFRESH_COOKIE_PATH,
        "max_age": max_age_seconds,
    }


def clear_refresh_cookie_kwargs(*, secure: bool = True) -> dict[str, object]:
    return {
        "key": REFRESH_COOKIE_NAME,
        "path": REFRESH_COOKIE_PATH,
        "httponly": True,
        "secure": secure,
        "samesite": "strict",
    }
