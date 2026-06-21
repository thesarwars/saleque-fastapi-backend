"""Unit tests for notification channel handlers.

T5: email.deliver calls send_email with rendered body.
T5: sms.deliver calls twilio.send_sms.
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _make_notification(
    event_kind: str = "task.assigned",
    payload: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid7(),
        user_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        event_kind=event_kind,
        payload=payload or {"task_id": str(uuid.uuid7()), "title": "Fix the bug"},
        channels=["in_app", "email"],
        deep_link="/tasks/abc",
        read_at=None,
        created_at=datetime.datetime.now(datetime.UTC),
    )


# ---------------------------------------------------------------------------
# T5: in_app channel (no-op)
# ---------------------------------------------------------------------------


class TestInAppChannel:
    def test_deliver_returns_none(self) -> None:
        from app.modules.notification.channels import in_app
        notif = _make_notification()
        result = in_app.deliver(notif, {})
        assert result is None


# ---------------------------------------------------------------------------
# T5: email channel
# ---------------------------------------------------------------------------


class TestEmailChannel:
    def test_deliver_calls_send_email(self) -> None:
        from app.modules.notification.channels import email as email_ch

        notif = _make_notification()
        recipient_ctx = {"email": "assignee@example.com"}

        with patch("app.modules.notification.channels.email.send_email") as mock_send:
            email_ch.deliver(notif, recipient_ctx)

        mock_send.assert_called_once()
        call_kwargs = mock_send.call_args.kwargs
        assert call_kwargs["to"] == "assignee@example.com"
        assert call_kwargs["subject"] == "You have been assigned a task"
        assert "html_body" in call_kwargs
        assert "Fix the bug" in call_kwargs["html_body"]

    def test_deliver_skips_when_no_email(self) -> None:
        """No email in recipient_ctx — deliver returns without calling send_email."""
        from app.modules.notification.channels import email as email_ch

        notif = _make_notification()
        with patch("app.modules.notification.channels.email.send_email") as mock_send:
            email_ch.deliver(notif, {})
        mock_send.assert_not_called()

    def test_deliver_raises_on_send_failure(self) -> None:
        from app.modules.notification.channels import email as email_ch

        notif = _make_notification()
        with (
            patch(
                "app.modules.notification.channels.email.send_email",
                side_effect=Exception("SMTP error"),
            ),
            pytest.raises(Exception, match="SMTP error"),
        ):
            email_ch.deliver(notif, {"email": "test@example.com"})

    def test_text_body_included(self) -> None:
        from app.modules.notification.channels import email as email_ch

        notif = _make_notification()
        with patch("app.modules.notification.channels.email.send_email") as mock_send:
            email_ch.deliver(notif, {"email": "x@y.com"})

        kwargs = mock_send.call_args.kwargs
        assert kwargs.get("text_body") is not None


# ---------------------------------------------------------------------------
# T5: sms channel
# ---------------------------------------------------------------------------


class TestSmsChannel:
    def test_deliver_calls_send_sms(self) -> None:
        from app.modules.notification.channels import sms as sms_ch

        notif = _make_notification()
        recipient_ctx = {"phone": "+15550001234"}

        with patch("app.modules.notification.channels.sms.send_sms") as mock_sms:
            sms_ch.deliver(notif, recipient_ctx)

        mock_sms.assert_called_once()
        call_kwargs = mock_sms.call_args.kwargs
        assert call_kwargs["to"] == "+15550001234"
        assert (
            "task" in call_kwargs["body"].lower()
            or "Fix the bug" in call_kwargs["body"]
        )

    def test_deliver_skips_when_no_phone(self) -> None:
        from app.modules.notification.channels import sms as sms_ch

        notif = _make_notification()
        with patch("app.modules.notification.channels.sms.send_sms") as mock_sms:
            sms_ch.deliver(notif, {})
        mock_sms.assert_not_called()

    def test_deliver_raises_on_sms_failure(self) -> None:
        from app.modules.notification.channels import sms as sms_ch

        notif = _make_notification()
        with (
            patch(
                "app.modules.notification.channels.sms.send_sms",
                side_effect=RuntimeError("Twilio error"),
            ),
            pytest.raises(RuntimeError, match="Twilio error"),
        ):
            sms_ch.deliver(notif, {"phone": "+15550001234"})
