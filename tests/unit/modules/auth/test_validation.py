import pytest
from app.modules.auth.validation import (
    normalize_email,
    validate_password_policy,
    validate_phone_e164,
)


def test_normalize_email_lowercases() -> None:
    assert normalize_email("User@Example.COM") == "user@example.com"


def test_validate_phone_e164() -> None:
    assert validate_phone_e164("+14155552671") == "+14155552671"


def test_validate_phone_invalid() -> None:
    with pytest.raises(ValueError):
        validate_phone_e164("123")


def test_validate_password_policy_accepts_compliant_password() -> None:
    assert validate_password_policy("password123") == "password123"


@pytest.mark.parametrize(
    "weak_password",
    [
        "short1",  # too short
        "nodigitsatall",  # no digit
        "1234567890",  # no letter
    ],
)
def test_validate_password_policy_rejects_noncompliant_password(weak_password: str) -> None:
    with pytest.raises(ValueError):
        validate_password_policy(weak_password)
