"""Redis key builders and TTLs for auth flows."""

from __future__ import annotations

VERIFY_TOKEN_TTL_SECONDS = 24 * 60 * 60
RESEND_VERIFY_RATE_TTL_SECONDS = 60 * 60
RESEND_VERIFY_MAX_PER_HOUR = 3

LOGIN_FAIL_EMAIL_TTL_SECONDS = 15 * 60
LOGIN_FAIL_IP_TTL_SECONDS = 60 * 60
LOGIN_LOCK_TTL_SECONDS = 15 * 60
LOGIN_FAIL_MAX_ATTEMPTS = 5

RESET_TOKEN_TTL_SECONDS = 60 * 60
FORGOT_RATE_TTL_SECONDS = 60 * 60
FORGOT_EMAIL_MAX_PER_HOUR = 3
FORGOT_IP_MAX_PER_HOUR = 10

OAUTH_STATE_TTL_SECONDS = 5 * 60


def verify_token_key(token_hash: str) -> str:
    return f"verify:{token_hash}"


def resend_verify_rate_key(email_hash: str) -> str:
    return f"auth:resend:verify:{email_hash}"


def login_fail_email_key(email_hash: str) -> str:
    return f"auth:fail:email:{email_hash}"


def login_fail_ip_key(ip: str) -> str:
    return f"auth:fail:ip:{ip}"


def login_lock_email_key(email_hash: str) -> str:
    return f"auth:lock:email:{email_hash}"


def reset_token_key(token_hash: str) -> str:
    return f"reset:{token_hash}"


def forgot_email_rate_key(email_hash: str) -> str:
    return f"auth:forgot:email:{email_hash}"


def forgot_ip_rate_key(ip: str) -> str:
    return f"auth:forgot:ip:{ip}"


def oauth_state_key(state_hash: str) -> str:
    return f"oauth:state:{state_hash}"
