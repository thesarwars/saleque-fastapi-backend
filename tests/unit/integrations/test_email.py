from unittest.mock import MagicMock, patch

import httpx
import pytest
from app.core.config import Settings
from app.integrations.email import send_email


@pytest.fixture
def resend_settings() -> Settings:
    return Settings(
        RESEND_API_KEY="re_test",
        EMAIL_FROM="support@thesarwar.site",
    )


@pytest.fixture
def smtp_settings() -> Settings:
    return Settings(
        RESEND_API_KEY=None,
        EMAIL_FROM="noreply@saleque.local",
        SMTP_HOST="mailhog",
        SMTP_PORT=1025,
    )


def test_send_email_uses_resend_when_api_key_set(resend_settings: Settings) -> None:
    mock_response = MagicMock(spec=httpx.Response)
    mock_response.raise_for_status = MagicMock()

    with patch("app.integrations.email.httpx.post", return_value=mock_response) as mock_post:
        send_email(
            resend_settings,
            to="user@example.com",
            subject="Verify",
            html_body="<p>Hi</p>",
            text_body="Hi",
        )

    mock_post.assert_called_once()
    call_kwargs = mock_post.call_args.kwargs
    assert call_kwargs["json"] == {
        "from": "support@thesarwar.site",
        "to": ["user@example.com"],
        "subject": "Verify",
        "html": "<p>Hi</p>",
        "text": "Hi",
    }
    assert call_kwargs["headers"]["Authorization"] == "Bearer re_test"


def test_send_email_uses_smtp_without_api_key(smtp_settings: Settings) -> None:
    with (
        patch("app.integrations.email.smtplib.SMTP") as mock_smtp_cls,
        patch("app.integrations.email.httpx.post") as mock_post,
    ):
        mock_smtp = mock_smtp_cls.return_value.__enter__.return_value
        send_email(
            smtp_settings,
            to="user@example.com",
            subject="Verify",
            html_body="<p>Hi</p>",
        )

    mock_post.assert_not_called()
    mock_smtp_cls.assert_called_once_with("mailhog", 1025)
    mock_smtp.send_message.assert_called_once()
