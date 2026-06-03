"""Input validation helpers for auth."""

from __future__ import annotations

import phonenumbers
from pydantic import EmailStr


def normalize_email(email: EmailStr | str) -> str:
    return str(email).strip().lower()


def validate_phone_e164(phone: str) -> str:
    try:
        parsed = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException as exc:
        raise ValueError("Invalid phone number") from exc
    if not phonenumbers.is_valid_number(parsed):
        raise ValueError("Invalid phone number")
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
