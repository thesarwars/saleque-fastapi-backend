"""Twilio SMS integration.

Sends SMS via the Twilio REST API using httpx (sync).
Requires TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, and TWILIO_FROM_NUMBER to be
configured in Settings; raises RuntimeError if unconfigured.
"""

from __future__ import annotations

import logging

import httpx

from app.core.config import Settings

logger = logging.getLogger(__name__)

TWILIO_MESSAGES_URL = "https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"


def send_sms(settings: Settings, *, to: str, body: str) -> None:
    """Send an SMS message via Twilio.

    Raises RuntimeError if Twilio is not configured.
    Raises httpx.HTTPStatusError on non-2xx Twilio response.
    """
    if (
        not settings.twilio_account_sid
        or not settings.twilio_auth_token
        or not settings.twilio_from_number
    ):
        raise RuntimeError(
            "Twilio is not configured. Set TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, "
            "and TWILIO_FROM_NUMBER environment variables."
        )

    url = TWILIO_MESSAGES_URL.format(account_sid=settings.twilio_account_sid)
    response = httpx.post(
        url,
        auth=(settings.twilio_account_sid, settings.twilio_auth_token),
        data={"From": settings.twilio_from_number, "To": to, "Body": body},
        timeout=30.0,
    )
    response.raise_for_status()
    logger.info("sms: sent to %s via Twilio", to)
