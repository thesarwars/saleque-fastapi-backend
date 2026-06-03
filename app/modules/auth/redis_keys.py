"""Redis key builders and TTLs for auth flows."""

from __future__ import annotations

VERIFY_TOKEN_TTL_SECONDS = 24 * 60 * 60
RESEND_VERIFY_RATE_TTL_SECONDS = 60 * 60
RESEND_VERIFY_MAX_PER_HOUR = 3


def verify_token_key(token_hash: str) -> str:
    return f"verify:{token_hash}"


def resend_verify_rate_key(email_hash: str) -> str:
    return f"auth:resend:verify:{email_hash}"
