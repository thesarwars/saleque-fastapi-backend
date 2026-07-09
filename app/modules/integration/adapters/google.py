"""Google adapter — EPIC-24, STORY-075 (T6); live status wired in EPIC-24 follow-up.

Google Calendar sync is owned by EPIC-19 (see app/modules/calendar/); this
adapter only surfaces a read-only marketplace card for it, scoped to Calendar
only — Gmail/Drive are not built.  connect() / disconnect() / config() /
update_config() always raise 422 E_NOT_AVAILABLE: the connection is managed
from Settings → Profile, not the integrations marketplace.

``live_status()`` reflects whether the ACTING USER (``ctx.user_id``) has an
active Google Calendar connection, via a lazy ``CalendarService`` read (the
sanctioned cross-module seam — mirrors ``StripeAdapter``'s lazy
``OrganizationService`` read). Returns None (fall back to the stored row /
default_status) when there is no acting user in context, or when Google
Calendar sync is not configured in this environment.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError
from app.modules.integration.adapters.base import Adapter, AdapterContext
from app.modules.integration.schemas import ConfigPatchRequest, ConnectResponse

_NOT_AVAILABLE_MSG = (
    "Google integration flows are not available from the integrations "
    "marketplace. Manage Google Calendar sync from Settings → Profile."
)


class GoogleAdapter(Adapter):
    """Non-connectable Calendar card whose status mirrors the user's real connection."""

    @property
    def kind(self) -> str:
        return "google"

    @property
    def display(self) -> dict[str, Any]:
        return {
            "name": "Google Workspace",
            "description": (
                "Sync your tasks and events with Google Calendar. "
                "Manage it in Settings → Profile."
            ),
            "category": "productivity",
            "connectable": False,
            "degraded": False,
            "default_status": "disconnected",
        }

    async def connect(self, ctx: AdapterContext) -> ConnectResponse:
        raise AppError(
            code="E_NOT_AVAILABLE",
            message=_NOT_AVAILABLE_MSG,
            status_code=422,
        )

    async def disconnect(self, ctx: AdapterContext) -> None:
        raise AppError(
            code="E_NOT_AVAILABLE",
            message=_NOT_AVAILABLE_MSG,
            status_code=422,
        )

    async def live_status(self, ctx: AdapterContext) -> str | None:
        """Return 'connected' when *ctx.user_id* has an active Google Calendar
        connection, 'disconnected' otherwise; None (fall back to the stored
        row / default_status) when there is no acting user, or when Google
        Calendar sync is not configured in this environment.

        Lazy import — the ONLY path this adapter uses to touch calendar data
        (mirrors ``StripeAdapter.live_status()``'s lazy ``OrganizationService``
        read).
        """
        if ctx.user_id is None:
            return None

        from app.modules.calendar.service import CalendarService

        try:
            result = await CalendarService(ctx.session, settings=ctx.settings).get_status(
                user_id=ctx.user_id
            )
        except AppError:
            return None
        return "connected" if result.connected else "disconnected"

    async def config(self, ctx: AdapterContext) -> dict[str, Any]:
        raise AppError(
            code="E_NOT_AVAILABLE",
            message=_NOT_AVAILABLE_MSG,
            status_code=422,
        )

    async def update_config(
        self,
        ctx: AdapterContext,
        patch: ConfigPatchRequest,
    ) -> dict[str, Any]:
        raise AppError(
            code="E_NOT_AVAILABLE",
            message=_NOT_AVAILABLE_MSG,
            status_code=422,
        )

    async def notify(
        self,
        ctx: AdapterContext,
        event_kind: str,
        payload: dict[str, Any],
    ) -> None:
        # Google does not route event notifications in this stub; no-op.
        return
