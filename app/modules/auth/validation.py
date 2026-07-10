"""Input validation helpers for auth."""

from __future__ import annotations

import re

import phonenumbers
from pydantic import EmailStr

PASSWORD_MIN_LENGTH = 10


def normalize_email(email: EmailStr | str) -> str:
    return str(email).strip().lower()


def validate_password_policy(password: str) -> str:
    """Enforce the STORY-001 password policy.

    Mirrors the frontend's ``isPasswordPolicyMet`` (PasswordStrengthIndicator.tsx)
    exactly: at least 10 characters, one letter, and one digit.
    """
    if (
        len(password) < PASSWORD_MIN_LENGTH
        or re.search(r"[a-zA-Z]", password) is None
        or re.search(r"\d", password) is None
    ):
        raise ValueError(
            "Password must be at least 10 characters and include a letter and a digit"
        )
    return password


def validate_phone_e164(phone: str) -> str:
    try:
        parsed = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException as exc:
        raise ValueError("Invalid phone number") from exc
    if not phonenumbers.is_valid_number(parsed):
        raise ValueError("Invalid phone number")
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
