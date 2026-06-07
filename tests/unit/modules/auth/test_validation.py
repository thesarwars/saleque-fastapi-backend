import pytest
from app.modules.auth.validation import normalize_email, validate_phone_e164


def test_normalize_email_lowercases() -> None:
    assert normalize_email("User@Example.COM") == "user@example.com"


def test_validate_phone_e164() -> None:
    assert validate_phone_e164("+14155552671") == "+14155552671"


def test_validate_phone_invalid() -> None:
    with pytest.raises(ValueError):
        validate_phone_e164("123")
