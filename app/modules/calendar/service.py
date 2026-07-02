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

import logging
import uuid

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.redis import get_redis
from app.core.security import hash_token, sign_oauth_state, verify_oauth_state
from app.db.rls import RlsContext, apply_session_rls, set_rls_context
from app.integrations.google_calendar import (
    GoogleCalendarError,
    get_google_calendar_client,
)
from app.integrations.token_crypto import TokenCrypto, get_token_crypto
from app.modules.auth.redis_keys import OAUTH_STATE_TTL_SECONDS, oauth_state_key
from app.modules.calendar.repository import (
    CalendarConnectionRepository,
    CalendarEventSyncRepository,
)
from app.modules.calendar.schemas import (
    CalendarConnectStartResponse,
    CalendarStatusResponse,
)

logger = logging.getLogger(__name__)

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
        redis: Redis | None = None,
    ) -> None:
        self._session = session
        self._settings: Settings = settings or get_settings()
        self._redis = redis or get_redis()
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

        Builds a signed CSRF state payload (``{nonce, provider:
        "google_calendar", user_id}`` — H5, non-secret) and a single-use
        Redis nonce keyed on ``hash(nonce)`` with the shared
        ``OAUTH_STATE_TTL_SECONDS`` TTL and ``user_id`` stored as the VALUE
        (H6, defence-in-depth vs account-linking), then returns the Google
        authorization URL via ``GoogleCalendarClient.build_authorization_url``
        (``app/integrations/google_calendar.py``, T6).
        """
        self._require_calendar_enabled()

        nonce = str(uuid.uuid7())
        state = sign_oauth_state(
            {
                "nonce": nonce,
                "provider": GOOGLE_CALENDAR_PROVIDER,
                "user_id": str(user_id),
            },
            secret=self._settings.jwt_secret,
        )
        await self._redis.set(
            oauth_state_key(hash_token(nonce)),
            str(user_id),
            ex=OAUTH_STATE_TTL_SECONDS,
        )

        client = get_google_calendar_client()
        return CalendarConnectStartResponse(auth_url=client.build_authorization_url(state))

    async def handle_callback(
        self,
        *,
        code: str | None,
        state: str,
        error: str | None = None,
    ) -> str:
        """Complete the Google Calendar OAuth callback and return a redirect URL.

        No JWT guard on the route calling this method — the caller's
        identity comes entirely from the signed ``state`` payload, not a
        bearer token (Google's server redirects the browser here). On
        success, returns ``f"{frontend_url}/settings/profile?google=connected"``.
        On any failure this method RAISES (never logs tokens/code — H2); the
        route's existing generic ``except Exception`` handler converts that
        into the ``...?google=error`` redirect (mirrors the Slack callback's
        try/except-then-redirect shape in
        ``app/modules/integration/api/internal.py``) — so failures never leak
        details to the browser.

        Order of operations
        --------------------
        1. Verify the HMAC signature on ``state`` and that
           ``state["provider"] == "google_calendar"`` (H1 — reject a
           login-issued state replayed into this callback).
        2. Atomically check-and-delete the single-use Redis nonce, asserting
           its stored value equals ``state["user_id"]`` (H6, CSRF guard vs
           account-linking).
        3. Set a per-user RLS context (``app.user_id`` from the state) BEFORE
           upserting the row (H4 — never write under a bootstrap-wide
           context; this route has no tenant JWT to derive one from).
        4. Exchange ``code`` for tokens via ``GoogleCalendarClient``,
           Fernet-encrypt both tokens (never log them — H2), and
           ``CalendarConnectionRepository.upsert_connection(...,
           status="connected")``.
        """
        self._require_calendar_enabled()
        frontend_url = self._settings.frontend_url.rstrip("/")

        if error:
            # Google reports e.g. access_denied — never surface the raw value.
            raise AppError(
                "E_OAUTH_DENIED",
                "Google Calendar authorization was denied",
                status_code=403,
            )
        if not code:
            raise AppError(
                "E_OAUTH_STATE_INVALID", "Missing authorization code", status_code=400
            )

        try:
            payload = verify_oauth_state(state, secret=self._settings.jwt_secret)
        except ValueError as exc:
            raise AppError(
                "E_OAUTH_STATE_INVALID", "Invalid OAuth state", status_code=400
            ) from exc

        # H1 — reject a login-issued (or any other provider's) state replayed here.
        if payload.get("provider") != GOOGLE_CALENDAR_PROVIDER:
            raise AppError(
                "E_OAUTH_STATE_INVALID",
                "OAuth state was not issued for Google Calendar",
                status_code=400,
            )

        nonce = payload.get("nonce")
        user_id_raw = payload.get("user_id")
        if not nonce or not user_id_raw:
            raise AppError(
                "E_OAUTH_STATE_INVALID", "OAuth state payload is incomplete", status_code=400
            )

        # H6 — single-use nonce: read-then-delete (burn it regardless of the
        # outcome below so it can never be replayed), and assert its stored
        # value is the SAME user_id carried in the signed state.
        nonce_key = oauth_state_key(hash_token(str(nonce)))
        stored_user_id = await self._redis.get(nonce_key)
        await self._redis.delete(nonce_key)
        if not stored_user_id:
            raise AppError(
                "E_OAUTH_STATE_EXPIRED",
                "OAuth state expired or already used",
                status_code=400,
            )
        if str(stored_user_id) != str(user_id_raw):
            raise AppError(
                "E_OAUTH_STATE_INVALID",
                "OAuth state does not match the authenticated user",
                status_code=400,
            )

        try:
            user_id = uuid.UUID(str(user_id_raw))
        except ValueError as exc:
            raise AppError(
                "E_OAUTH_STATE_INVALID", "Invalid OAuth state user", status_code=400
            ) from exc

        # H4 — per-user RLS context BEFORE the write; this route is
        # JWT-unguarded so there is no existing tenant context to reuse.
        set_rls_context(RlsContext(user_id=user_id, bypass=False))
        await apply_session_rls(self._session)

        client = get_google_calendar_client()
        try:
            tokens = await client.exchange_code(code)
        except GoogleCalendarError as exc:
            raise AppError(
                "E_OAUTH_EXCHANGE_FAILED",
                "Failed to connect Google Calendar",
                status_code=502,
            ) from exc

        crypto = self._token_crypto()
        access_token_encrypted = crypto.encrypt(tokens.access_token)
        if tokens.refresh_token is not None:
            refresh_token_encrypted: str | None = crypto.encrypt(tokens.refresh_token)
        else:
            # Google only reissues a refresh_token on the very first consent
            # grant (or when prompt=consent forces re-consent); fall back to
            # whatever was previously stored so a reconnect never loses it.
            existing = await self._connections.get_active_connection(
                user_id=user_id, provider=GOOGLE_CALENDAR_PROVIDER
            )
            refresh_token_encrypted = existing.refresh_token_encrypted if existing else None

        await self._connections.upsert_connection(
            user_id=user_id,
            provider=GOOGLE_CALENDAR_PROVIDER,
            status="connected",
            scopes=tokens.scope,
            access_token_encrypted=access_token_encrypted,
            refresh_token_encrypted=refresh_token_encrypted,
            token_expires_at=tokens.expires_at,
        )

        return f"{frontend_url}/settings/profile?google=connected"

    async def disconnect(
        self,
        *,
        user_id: uuid.UUID,
    ) -> None:
        """Disconnect the caller's Google Calendar connection.

        Deliberately does NOT call ``_require_calendar_enabled()`` (H3) —
        disconnect must always be able to clear a stuck/errored connection,
        even when creds have since been unset; it degrades GRACEFULLY
        instead of 422ing. Idempotent: a no-op when there is no active
        connection to begin with. Best-effort remote revoke via
        ``GoogleCalendarClient.revoke`` (all failures swallowed — network
        errors, disabled creds, already-revoked tokens), then
        ``CalendarConnectionRepository.upsert_connection(...,
        status="disconnected", access_token_encrypted=None,
        refresh_token_encrypted=None)`` — the row stays live (D4: no
        ``soft_delete_connection`` call, no ``deleted_at``) so the same
        (user_id, provider) row is reused on reconnect (no-permanent-deletes
        rule).
        """
        connection = await self._connections.get_active_connection(
            user_id=user_id, provider=GOOGLE_CALENDAR_PROVIDER
        )
        if connection is None:
            return  # already disconnected / never connected — idempotent no-op

        if self._settings.google_calendar_enabled and connection.access_token_encrypted:
            try:
                crypto = self._token_crypto()
                access_token = crypto.decrypt(connection.access_token_encrypted)
                client = get_google_calendar_client()
                await client.revoke(access_token)
            except Exception:  # noqa: BLE001 — best-effort; never block disconnect
                logger.warning(
                    "calendar_disconnect: best-effort remote token revoke failed (swallowed)"
                )

        await self._connections.upsert_connection(
            user_id=user_id,
            provider=GOOGLE_CALENDAR_PROVIDER,
            status="disconnected",
            access_token_encrypted=None,
            refresh_token_encrypted=None,
        )

    async def get_status(
        self,
        *,
        user_id: uuid.UUID,
    ) -> CalendarStatusResponse:
        """Return the caller's Google Calendar connection status."""
        self._require_calendar_enabled()
        connection = await self._connections.get_active_connection(
            user_id=user_id, provider=GOOGLE_CALENDAR_PROVIDER
        )
        if connection is None:
            return CalendarStatusResponse(connected=False)
        return CalendarStatusResponse(
            connected=connection.status == "connected",
            provider=connection.provider,
            status=connection.status,
            last_synced_at=connection.last_synced_at,
            last_error=connection.last_error,
        )

    def _token_crypto(self) -> TokenCrypto:
        """Build a Fernet ``TokenCrypto`` from the shared token encryption key."""
        return get_token_crypto(self._settings.token_encryption_key)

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
