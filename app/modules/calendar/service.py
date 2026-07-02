"""CalendarService — EPIC-19, STORY-072 (T7 scaffold).

Owns the per-user Google Calendar connect/disconnect/status surface and the
outbound/inbound sync orchestration. This revision (T7) provides the
degrade-to-422 gate and typed method stubs only; T8 (connect/callback/
disconnect), T9 (outbound sync), T10 (inbound sync + auto-disconnect), and
T11 (admin trigger) fill in the bodies — see each method's docstring for
which task owns it.

Degrade-to-422 (mirrors Slack — app/modules/integration/service.py:343)
-------------------------------------------------------------------------
``google_calendar_enabled`` is False until ``google_oauth_client_id`` /
``google_oauth_client_secret`` / ``google_calendar_redirect_uri`` are all
configured (see ``app.core.config.Settings.google_calendar_enabled``, T5).
``_require_calendar_enabled()`` raises the project's 422 AppError when the
gate is closed. Per the sign-off addendum (H3), the 422 gate applies to
connect / callback / status / admin-jobs ONLY — ``disconnect`` degrades
gracefully instead (it must always be able to clear a stuck connection, even
if creds were unset after the fact) and does not call this helper.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.modules.calendar.repository import (
    CalendarConnectionRepository,
    CalendarEventSyncRepository,
)
from app.modules.calendar.schemas import (
    CalendarConnectStartResponse,
    CalendarStatusResponse,
)

#: The only provider this module supports today (Google Calendar). Kept as a
#: module constant rather than hard-coded string literals scattered across
#: T8/T9/T10 call sites.
GOOGLE_CALENDAR_PROVIDER = "google_calendar"


class CalendarService:
    """Service layer for the calendar module.

    Instantiated per-request (routes) or per-worker-session (T9/T10 workers,
    which pass a ``worker_session_factory`` session running under
    ``set_rls_bypass(True)`` — see ``app.db.rls``).
    """

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings | None = None,
    ) -> None:
        self._session = session
        self._settings: Settings = settings or get_settings()
        self._connections = CalendarConnectionRepository(session)
        self._event_sync = CalendarEventSyncRepository(session)

    # ------------------------------------------------------------------
    # 422 degrade-to-disabled gate
    # ------------------------------------------------------------------

    def _require_calendar_enabled(self) -> None:
        """Raise AppError(422) when Google Calendar sync is not configured.

        Mirrors the Slack gate in ``IntegrationService`` — see
        ``app/modules/integration/service.py:343``
        (``if not self._settings.slack_enabled: raise AppError(..., 422)``).

        Called by: connect_start, get_status, admin_trigger. NOT called by
        disconnect (H3 — must degrade gracefully, not 422).
        """
        if not self._settings.google_calendar_enabled:
            raise AppError(
                code="E_NOT_AVAILABLE",
                message="Google Calendar sync is not configured.",
                status_code=422,
            )

    # ------------------------------------------------------------------
    # Connect / callback / disconnect / status (T8)
    # ------------------------------------------------------------------

    async def connect_start(
        self,
        *,
        user_id: uuid.UUID,
    ) -> CalendarConnectStartResponse:
        """Begin the Google Calendar OAuth flow for *user_id*.

        T8 fills this in: calls ``_require_calendar_enabled()`` first, then
        builds a signed CSRF state payload
        (``{nonce, provider: "google_calendar", user_id}`` — H5, non-secret),
        stores the nonce in Redis with the shared ``OAUTH_STATE_TTL_SECONDS``
        TTL keyed on ``user_id`` as the value (H6), and returns the Google
        authorization URL via ``GoogleCalendarClient.build_authorization_url``
        (``app/integrations/google_calendar.py``, T6).
        """
        raise NotImplementedError("T8 implements CalendarService.connect_start")

    async def handle_callback(
        self,
        *,
        code: str | None,
        state: str,
        error: str | None = None,
    ) -> str:
        """Complete the Google Calendar OAuth callback and return a redirect URL.

        T8 fills this in. No JWT guard on the route calling this method — the
        caller's identity comes entirely from the signed ``state`` payload,
        not a bearer token (Google's server redirects the browser here).
        Must, in order:
          1. Verify the HMAC signature on ``state`` and that
             ``state["provider"] == "google_calendar"`` (H1 — reject a
             login-issued state replayed into this callback).
          2. Atomically check-and-delete the Redis nonce, asserting its
             stored value equals ``state["user_id"]`` (H6, CSRF guard).
          3. Set a per-user RLS context (``app.user_id`` from the state) via
             ``app.db.rls.set_tenant_context``/``apply_session_rls`` BEFORE
             upserting the row (H4 — never write under a bootstrap-wide
             context).
          4. Exchange ``code`` for tokens via ``GoogleCalendarClient``,
             Fernet-encrypt both tokens (never log them — H2), and
             ``CalendarConnectionRepository.upsert_connection(...,
             status="connected")``.
          5. Return ``f"{frontend_url}/settings/profile?google=connected"``
             (or ``...?google=error`` on failure, mirroring the Slack
             callback's try/except-then-redirect shape in
             ``app/modules/integration/api/internal.py``).
        """
        raise NotImplementedError("T8 implements CalendarService.handle_callback")

    async def disconnect(
        self,
        *,
        user_id: uuid.UUID,
    ) -> None:
        """Disconnect the caller's Google Calendar connection.

        T8 fills this in. Deliberately does NOT call
        ``_require_calendar_enabled()`` (H3) — disconnect must always be
        able to clear a stuck/errored connection, even when creds have since
        been unset. Best-effort remote revoke via
        ``GoogleCalendarClient.revoke`` (swallow failures), then
        ``CalendarConnectionRepository.upsert_connection(...,
        status="disconnected", access_token_encrypted=None,
        refresh_token_encrypted=None)`` — row stays live (no
        ``soft_delete_connection`` call; see that method's docstring for
        why), no row delete (no-permanent-deletes rule).
        """
        raise NotImplementedError("T8 implements CalendarService.disconnect")

    async def get_status(
        self,
        *,
        user_id: uuid.UUID,
    ) -> CalendarStatusResponse:
        """Return the caller's Google Calendar connection status.

        T8 fills this in: calls ``_require_calendar_enabled()`` first, then
        ``CalendarConnectionRepository.get_active_connection(user_id=...,
        provider=GOOGLE_CALENDAR_PROVIDER)`` and maps the row (or absence of
        one) onto ``CalendarStatusResponse``.
        """
        raise NotImplementedError("T8 implements CalendarService.get_status")

    # ------------------------------------------------------------------
    # Outbound sync (T9)
    # ------------------------------------------------------------------

    async def sync_outbound(
        self,
        *,
        task_id: uuid.UUID,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> None:
        """Mirror a task's ``due_at`` onto the assignee's Google Calendar.

        T9 fills this in. Called from a worker
        (``app/workers/tasks/calendar_sync.py::sync_task_outbound``, running
        under ``worker_session_factory`` + ``set_rls_bypass(True)``), which
        is itself enqueued via a route-level ``enqueue_task_sync(task_id)``
        call from the task API on create/update/complete/delete (mirrors
        ``enqueue_fanout`` — service-surface call only, never
        repository/models). Silently no-ops when the assignee has no
        connected calendar. Idempotent via
        ``CalendarEventSyncRepository.upsert_mapping``'s ON CONFLICT target.
        """
        raise NotImplementedError("T9 implements CalendarService.sync_outbound")

    # ------------------------------------------------------------------
    # Inbound sync (T10)
    # ------------------------------------------------------------------

    async def poll_inbound(self) -> None:
        """Sweep active connections and reconcile inbound Google Calendar changes.

        T10 fills this in. Runs under ``worker_session_factory`` +
        ``set_rls_bypass(True)`` (never the web session factory); every
        query still filters explicitly by ``user_id`` / ``workspace_id``
        (R4) since bypass disables the RLS policy. Uses
        ``sync_token``/``updated_min`` polling
        (``GoogleCalendarClient.list_changes``). Calendar-side event
        deletion -> mark the mapped task ``completed_at=now()``
        (configurable). Concurrent edits on both sides -> most-recent-wins,
        conflict logged (``CALENDAR_SYNC_CONFLICT``). Persistent 401 ->
        auto-disconnect (``status='disconnected'``, null tokens) + notify via
        the ``calendar.disconnected`` event kind (T12) — never logs the
        token on this path either (H2).
        """
        raise NotImplementedError("T10 implements CalendarService.poll_inbound")

    # ------------------------------------------------------------------
    # Admin trigger (T11)
    # ------------------------------------------------------------------

    async def admin_trigger(
        self,
        *,
        workspace_id: uuid.UUID,
    ) -> None:
        """Enqueue an inbound poll + outbound reconcile for *workspace_id*.

        T11 fills this in: calls ``_require_calendar_enabled()`` first. The
        route (``POST /api/internal/calendar/jobs/sync``) is guarded by the
        ``manage:integration:workspace`` permission (P1) — this method
        assumes the caller has already been authorized and just does the
        enqueue.
        """
        raise NotImplementedError("T11 implements CalendarService.admin_trigger")
