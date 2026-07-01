"""Google adapter — EPIC-24, STORY-075 (T6).

Google Workspace / Calendar / Gmail integration is planned for EPIC-19.  This
stub registers the provider in the catalogue with status 'coming_soon' so the
FE can render a teaser card.  Every operational method raises 422
E_NOT_AVAILABLE; the UI must disable all action buttons when
``connectable=False`` and ``status='coming_soon'``.

``default_status`` is set to ``'coming_soon'`` so that
``IntegrationService._card_from_adapter_and_row()`` surfaces 'coming_soon'
for any workspace where no stored row exists (which is every workspace, since
connect() is blocked).
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError
from app.modules.integration.adapters.base import Adapter, AdapterContext
from app.modules.integration.schemas import ConfigPatchRequest, ConnectResponse

_NOT_AVAILABLE_MSG = (
    "Google integration flows are not yet available. "
    "Full Google Workspace support is planned for EPIC-19."
)


class GoogleAdapter(Adapter):
    """Coming-soon stub for Google Workspace integration."""

    @property
    def kind(self) -> str:
        return "google"

    @property
    def display(self) -> dict[str, Any]:
        return {
            "name": "Google Workspace",
            "description": (
                "Connect Google Calendar, Gmail, and Drive to sync contacts "
                "and activities. Coming soon."
            ),
            "category": "productivity",
            "connectable": False,
            "degraded": False,
            # Drives status in list() / get() when no row is stored.
            # IntegrationService._card_from_adapter_and_row() falls back to
            # display.get("default_status", "disconnected") when row is None,
            # so setting this to 'coming_soon' is sufficient — no DB row
            # needed.
            "default_status": "coming_soon",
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
