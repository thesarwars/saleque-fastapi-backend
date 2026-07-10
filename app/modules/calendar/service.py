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

import datetime
import hashlib
import json
import logging
import uuid
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.redis import get_redis
from app.core.security import hash_token, sign_oauth_state, verify_oauth_state
from app.db.rls import RlsContext, apply_session_rls, set_rls_context
from app.integrations.google_calendar import (
    GoogleCalendarAuthError,
    GoogleCalendarClient,
    GoogleCalendarError,
    GoogleCalendarSyncTokenExpiredError,
    get_google_calendar_client,
)
from app.integrations.token_crypto import TokenCrypto, get_token_crypto
from app.modules.auth.redis_keys import OAUTH_STATE_TTL_SECONDS, oauth_state_key
from app.modules.calendar.models import CalendarConnection, CalendarEventSync
from app.modules.calendar.repository import (
    CalendarConnectionRepository,
    CalendarEventSyncRepository,
)
from app.modules.calendar.schemas import (
    CalendarAdminSyncResponse,
    CalendarConnectStartResponse,
    CalendarStatusResponse,
)

logger = logging.getLogger(__name__)

#: The only provider this module supports today (Google Calendar). Kept as a
#: module constant rather than hard-coded string literals scattered across
#: T8/T9/T10 call sites.
GOOGLE_CALENDAR_PROVIDER = "google_calendar"

#: STORY-072 syncs onto the assignee's PRIMARY Google Calendar (fork 6) — the
#: well-known Google alias for "the authenticated user's primary calendar",
#: never a literal calendar id.
GOOGLE_CALENDAR_ID = "primary"

#: Fixed event duration for a task's due_at instant. Tasks store a single
#: due_at timestamp (not a start/end range); a Google Calendar event requires
#: both, so a reasonable fixed block is used as the default duration.
_OUTBOUND_EVENT_DURATION = datetime.timedelta(minutes=30)

#: Proactive refresh buffer — treat a token as "expired" a little before its
#: actual expiry so a slow request never races the real cutoff.
_TOKEN_REFRESH_BUFFER = datetime.timedelta(seconds=60)

#: T10 — first-ever inbound poll for a connection has no ``sync_token`` yet;
#: fall back to Google's ``updatedMin`` filter over this trailing window
#: rather than pulling the entire calendar history.
_INITIAL_SYNC_LOOKBACK = datetime.timedelta(days=30)

#: review-gate FIX 2 — ``(task_id, workspace_id, organization_id)`` for a
#: task that ``poll_inbound`` just completed via an inbound Google Calendar
#: deletion and that is eligible for ``spawn_next_occurrence`` (see
#: ``_handle_inbound_deletion``). Threaded back up through
#: ``_reconcile_inbound_event`` / ``_poll_connection_inbound`` / ``poll_inbound``
#: exactly like ``new_notification_ids`` — this service method never enqueues
#: Celery tasks itself; only the worker, which owns the transaction boundary,
#: may enqueue POST-COMMIT.
SpawnCandidate = tuple[uuid.UUID, uuid.UUID, uuid.UUID]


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
        2. Atomically check-and-delete the single-use Redis nonce via a
           single ``GETDEL`` round-trip (m1 fix — a separate ``GET`` then
           ``DELETE`` leaves a race window where two concurrent callback
           requests replaying the SAME nonce could both observe it as
           still-present before either delete fires; ``GETDEL`` closes that
           window server-side), asserting its stored value equals
           ``state["user_id"]`` (H6, CSRF guard vs account-linking).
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

        # H6 / m1 fix — single-use nonce, consumed ATOMICALLY via GETDEL (one
        # Redis round-trip that gets the value AND deletes the key in a
        # single server-side operation — burns it regardless of the outcome
        # below so it can never be replayed, and cannot race a second,
        # concurrent callback for the same nonce), and assert its stored
        # value is the SAME user_id carried in the signed state.
        nonce_key = oauth_state_key(hash_token(str(nonce)))
        stored_user_id = await self._redis.getdel(nonce_key)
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
        assignee_user_id: uuid.UUID | None = None,
        remove_user_id: uuid.UUID | None = None,
    ) -> None:
        """Mirror a task's ``due_at`` onto the assignee's Google Calendar.

        Called from ``app/workers/tasks/calendar_sync.py::sync_task_outbound``
        (running under ``worker_session_factory`` + ``set_rls_bypass(True)``),
        itself enqueued via ``enqueue_task_sync(...)`` from the task API on
        create/update/complete/delete (mirrors ``enqueue_fanout`` — service-
        surface call only, never repository/models).

        MODULAR-MONOLITH boundary: the task is loaded via
        ``app.modules.task.service.TaskService`` (imported locally, the
        sanctioned cross-module seam — mirrors ``_notify_task_assigned``'s
        local import of ``NotificationService`` above), never via
        ``app.modules.task.models`` and never via a cross-module DB join.

        ``remove_user_id`` — force-removal for a SPECIFIC old assignee (M1 fix)
        -------------------------------------------------------------------------
        When supplied, this call does ONLY a force-removal of
        ``(task_id, remove_user_id)``'s Google event + mapping via
        :meth:`remove_outbound_for_user` and returns immediately — it never
        touches the task's current/resolved assignee. This exists because a
        reassignment/unassignment (A -> B, or A -> None) on a still-LIVE task
        is otherwise never reconciled for the OLD assignee A: the normal
        resolution below always re-reads ``task.assignee_user_id`` fresh, so
        a bare ``enqueue_task_sync(task_id, ...)`` call only ever sees the
        NEW assignee (or nobody) and A's stale Google event/mapping is
        orphaned forever. The task API's update route therefore issues a
        SEPARATE, dedicated ``enqueue_task_sync(..., remove_user_id=A)`` call
        IN ADDITION to (never instead of) the normal enqueue for the new
        assignee — see ``update_task`` in
        ``app/modules/task/api/internal.py``. Never mix ``remove_user_id``
        with ``assignee_user_id`` in one call; the delete-route fallback and
        this force-removal path are mutually exclusive concerns.

        ``assignee_user_id`` fallback (delete path)
        ---------------------------------------------
        ``TaskService.get()`` ALWAYS filters ``deleted_at IS NULL`` (there is
        no "get including soft-deleted" variant on the task service), so once
        the task API's DELETE route has committed a soft-delete, this method
        can no longer re-resolve the assignee from the task itself. The
        delete route therefore captures ``assignee_user_id`` BEFORE the
        soft-delete (entirely within the task module's own boundary — see
        ``delete_task`` in ``app/modules/task/api/internal.py``) and passes
        it through as this optional fallback. It is IGNORED whenever the task
        is still live: the freshly-resolved ``task.assignee_user_id`` always
        wins, so a reassignment that happened after this sync was enqueued is
        never raced by a stale caller-supplied value.

        Operation decision
        -------------------
        - Task not found (soft-deleted or gone), OR ``completed_at`` set, OR
          ``due_at`` cleared -> REMOVE: best-effort ``delete_event`` on
          Google (network/already-gone failures are swallowed — the mapping
          is retired regardless) then ``soft_delete_mapping`` (D4, never a
          hard delete).
        - Otherwise -> UPSERT: ``update_event`` when a mapping with a
          ``google_event_id`` already exists (same event, in place), else
          ``insert_event`` + ``upsert_mapping``.
        - No assignee, OR assignee has no ``status='connected'`` calendar
          connection, OR Google Calendar sync is not configured -> skip
          silently (no-op; fork 6).

        Idempotency
        -----------
        ``upsert_mapping``'s ON CONFLICT target on ``(task_id, user_id)``
        makes a replayed insert a no-op WRITE to the same row. On top of
        that, ``last_synced_hash`` short-circuits a replay with UNCHANGED
        content into a no-op Google API call entirely (no redundant
        ``update_event`` round-trip).
        """
        if remove_user_id is not None:
            # M1 fix — dedicated removal-only call; see the docstring section
            # above. Never falls through to the normal resolution below.
            await self.remove_outbound_for_user(task_id=task_id, user_id=remove_user_id)
            return

        from app.modules.task.service import TaskService  # noqa: PLC0415 — cross-module seam

        task_svc = TaskService(self._session)
        task = None
        try:
            task = await task_svc.get(task_id, workspace_id=workspace_id)
        except AppError as exc:
            if exc.status_code != 404:
                raise
            task = None  # soft-deleted (or genuinely gone) — see docstring above

        if task is not None:
            resolved_assignee = task.assignee_user_id
            is_removed = (
                task.deleted_at is not None
                or task.completed_at is not None
                or task.due_at is None
            )
            due_at = task.due_at
            name = task.name
            description = task.description
        else:
            resolved_assignee = assignee_user_id
            is_removed = True
            due_at = None
            name = None
            description = None

        if resolved_assignee is None:
            return  # no assignee -> no-op (fork 6)

        if not self._settings.google_calendar_enabled:
            logger.info(
                "calendar_sync: outbound skipped task=%s — Google Calendar sync "
                "not configured",
                task_id,
            )
            return

        connection = await self._connections.get_active_connection(
            user_id=resolved_assignee, provider=GOOGLE_CALENDAR_PROVIDER
        )
        if (
            connection is None
            or connection.status != "connected"
            or not connection.access_token_encrypted
        ):
            return  # assignee has no connected calendar -> skip silently

        # review-gate FIX 3 — serialize concurrent outbound syncs for the SAME
        # (task_id, resolved_assignee) pair. Without this, two concurrent
        # ``sync_task_outbound`` jobs (e.g. a duplicate/racing enqueue) can
        # both reach the "no mapping yet" branch below via a plain
        # check-then-act read, both call ``client.insert_event``, and create
        # TWO Google events for the same task/assignee — ``upsert_mapping``'s
        # ON CONFLICT then only keeps ONE mapping row, silently orphaning the
        # other Google event forever. A Postgres transaction-scoped advisory
        # lock closes the race: this call BLOCKS until any other transaction
        # holding the same key commits (or rolls back) — since the entire
        # ``sync_outbound`` call runs inside ONE ``session.begin()`` (see
        # ``app/workers/tasks/calendar_sync.py::_sync_task_outbound_async``),
        # the second racer only proceeds once the first's insert + mapping
        # write are durably committed, so it re-reads ``get_mapping`` below
        # and correctly takes the ``update_event`` branch instead of a second
        # ``insert_event``. ``hashtext()`` collapses the ``(task_id,
        # resolved_assignee)`` key to a single bigint lock id — held only for
        # this transaction's lifetime (``_xact_lock``, never an explicit
        # unlock), auto-released on commit/rollback.
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"calendar_outbound:{task_id}:{resolved_assignee}"},
        )

        mapping = await self._event_sync.get_mapping(task_id=task_id, user_id=resolved_assignee)

        if is_removed:
            if mapping is None:
                return  # nothing mapped -> nothing to remove
            if mapping.google_event_id:
                access_token = await self._ensure_fresh_access_token(connection)
                client = get_google_calendar_client()
                try:
                    await client.delete_event(
                        access_token, GOOGLE_CALENDAR_ID, mapping.google_event_id
                    )
                except GoogleCalendarError:
                    logger.warning(
                        "calendar_sync: outbound remove failed task=%s (swallowed; "
                        "mapping retired regardless)",
                        task_id,
                    )
            await self._event_sync.soft_delete_mapping(mapping)
            return

        # due_at is guaranteed non-None here (is_removed already covers the
        # due_at-is-None case above).
        event_body = self._build_outbound_event(
            name=name, description=description, due_at=due_at  # type: ignore[arg-type]
        )
        content_hash = self._content_hash(event_body)

        if (
            mapping is not None
            and mapping.google_event_id
            and mapping.last_synced_hash == content_hash
        ):
            return  # idempotent short-circuit — unchanged since last sync

        access_token = await self._ensure_fresh_access_token(connection)
        client = get_google_calendar_client()

        google_event_id: str | None
        if mapping is not None and mapping.google_event_id:
            result = await client.update_event(
                access_token, GOOGLE_CALENDAR_ID, mapping.google_event_id, event_body
            )
            google_event_id = mapping.google_event_id
        else:
            result = await client.insert_event(access_token, GOOGLE_CALENDAR_ID, event_body)
            google_event_id = result.get("id")

        await self._event_sync.upsert_mapping(
            organization_id=organization_id,
            workspace_id=workspace_id,
            user_id=resolved_assignee,
            task_id=task_id,
            status="synced",
            google_event_id=google_event_id,
            etag=result.get("etag"),
            last_synced_hash=content_hash,
        )

    async def remove_outbound_for_user(
        self,
        *,
        task_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> None:
        """Force-remove ``(task_id, user_id)``'s Google event + mapping (M1 fix).

        UNCONDITIONAL — unlike :meth:`sync_outbound`'s normal decision tree,
        this method never re-resolves the task's CURRENT assignee and never
        checks whether the task is still live. It exists specifically to
        clean up a PREVIOUS assignee's Google Calendar event after a
        reassignment/unassignment, a case ``sync_outbound`` itself cannot
        reach: on a still-live task, ``sync_outbound`` always re-reads
        ``task.assignee_user_id`` fresh, so it only ever sees the NEW
        assignee (or nobody) — the OLD assignee's mapping would otherwise be
        orphaned forever, with the stale event left sitting on their Google
        Calendar.

        Steps
        -----
        1. Look up the LIVE ``(task_id, user_id)`` mapping. No mapping ->
           no-op (idempotent — a replay after the mapping is already
           soft-deleted, or a user who was never actually mapped, does
           nothing).
        2. If the mapping has a ``google_event_id``, best-effort
           ``delete_event`` on *user_id*'s Google Calendar connection — H2:
           the access token is decrypted in-memory only via
           ``_ensure_fresh_access_token`` and never logged. Any failure
           (network, already-gone event, no connection, no usable token) is
           swallowed and logged (never a token value) — the mapping is
           retired regardless, exactly like ``sync_outbound``'s own removal
           path.
        3. ``soft_delete_mapping`` (D4) — never a hard delete; frees the
           partial-unique ``(task_id, user_id)`` slot for a future
           re-mapping (e.g. if *user_id* is reassigned back onto this task
           later).

        No-op (after best-effort cleanup) when *user_id* has no connected
        Google Calendar, or Google Calendar sync is not configured — the
        mapping is still retired either way so tracking of a Google event
        this module can no longer reach is never left dangling.
        """
        mapping = await self._event_sync.get_mapping(task_id=task_id, user_id=user_id)
        if mapping is None:
            return  # nothing mapped for this user -> nothing to remove (idempotent)

        if mapping.google_event_id and self._settings.google_calendar_enabled:
            connection = await self._connections.get_active_connection(
                user_id=user_id, provider=GOOGLE_CALENDAR_PROVIDER
            )
            if connection is not None and connection.access_token_encrypted:
                try:
                    access_token = await self._ensure_fresh_access_token(connection)
                    client = get_google_calendar_client()
                    await client.delete_event(
                        access_token, GOOGLE_CALENDAR_ID, mapping.google_event_id
                    )
                except (GoogleCalendarError, AppError):
                    # Network/already-gone/expired-token-with-no-refresh — all
                    # best-effort. Never let a Google-side failure block
                    # retiring the local mapping (H2: no token value logged).
                    logger.warning(
                        "calendar_sync: force-remove failed task=%s user=%s (swallowed; "
                        "mapping retired regardless)",
                        task_id,
                        user_id,
                    )

        await self._event_sync.soft_delete_mapping(mapping)

    async def _ensure_fresh_access_token(self, connection: CalendarConnection) -> str:
        """Return a usable plaintext access token, refreshing first if expired.

        H2: the decrypted token is returned in-memory only and NEVER logged.
        On refresh, every OTHER connection column (scopes/sync_token/
        channel_id/channel_expiration/last_error/last_synced_at) is passed
        through UNCHANGED to ``upsert_connection`` — that repository method's
        ON CONFLICT ``set_=`` clobbers any column not explicitly supplied, so
        omitting them here would silently wipe unrelated connection state.
        """
        crypto = self._token_crypto()
        now = datetime.datetime.now(datetime.UTC)
        expires_at = connection.token_expires_at
        needs_refresh = expires_at is not None and expires_at <= now + _TOKEN_REFRESH_BUFFER

        if not needs_refresh:
            return crypto.decrypt(connection.access_token_encrypted)  # type: ignore[arg-type]

        if not connection.refresh_token_encrypted:
            raise AppError(
                "E_CALENDAR_TOKEN_EXPIRED",
                "Google Calendar access token expired and no refresh token is available.",
                status_code=502,
            )

        refresh_token = crypto.decrypt(connection.refresh_token_encrypted)
        client = get_google_calendar_client()
        tokens = await client.refresh_access_token(refresh_token)

        access_token_encrypted = crypto.encrypt(tokens.access_token)
        refresh_token_encrypted = (
            crypto.encrypt(tokens.refresh_token)
            if tokens.refresh_token is not None
            else connection.refresh_token_encrypted
        )

        updated = await self._connections.upsert_connection(
            user_id=connection.user_id,
            provider=connection.provider,
            status="connected",
            scopes=connection.scopes,
            access_token_encrypted=access_token_encrypted,
            refresh_token_encrypted=refresh_token_encrypted,
            token_expires_at=tokens.expires_at,
            sync_token=connection.sync_token,
            channel_id=connection.channel_id,
            channel_expiration=connection.channel_expiration,
            last_error=None,
            last_synced_at=connection.last_synced_at,
        )
        # Keep the caller's in-memory row consistent in case it is reused
        # later in this same call (defensive; not currently re-read).
        connection.access_token_encrypted = updated.access_token_encrypted
        connection.refresh_token_encrypted = updated.refresh_token_encrypted
        connection.token_expires_at = updated.token_expires_at

        return tokens.access_token

    @staticmethod
    def _rfc3339(value: datetime.datetime) -> str:
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime.UTC)
        return value.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")

    def _build_outbound_event(
        self,
        *,
        name: str,
        description: str | None,
        due_at: datetime.datetime,
    ) -> dict[str, Any]:
        """Build the Google Calendar event resource for a task's ``due_at``.

        Tasks store a single due_at INSTANT (not a start/end range); Google
        Calendar events require both, so a fixed 30-minute block anchored on
        ``due_at`` is used as the outbound event's duration.
        """
        end = due_at + _OUTBOUND_EVENT_DURATION
        return {
            "summary": name,
            "description": description or "",
            "start": {"dateTime": self._rfc3339(due_at)},
            "end": {"dateTime": self._rfc3339(end)},
        }

    @staticmethod
    def _content_hash(event_body: dict[str, Any]) -> str:
        """Stable hash of the outbound event body — skips no-op Google writes."""
        canonical = json.dumps(event_body, sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()

    # ------------------------------------------------------------------
    # Inbound sync (T10)
    # ------------------------------------------------------------------

    async def poll_inbound(self) -> tuple[list[uuid.UUID], list[SpawnCandidate]]:
        """Sweep every connected user and reconcile inbound Google Calendar changes.

        Runs under ``worker_session_factory`` + ``set_rls_bypass(True)``
        (never the web session factory, see
        ``app/workers/tasks/calendar_sync.py::poll_calendar_inbound``); every
        query still filters explicitly by ``user_id`` / ``workspace_id`` (R4)
        since bypass disables the RLS policy.

        For each ``status='connected'`` connection (``CalendarConnectionRepository
        .list_connected``): poll via ``GoogleCalendarClient.list_changes``
        using the stored ``sync_token`` (falling back to ``updated_min`` on
        the very first poll — see ``_list_changes_for_connection``, which
        also transparently retries ONCE with ``sync_token=None`` on a 410
        ``GoogleCalendarSyncTokenExpiredError``). Each changed event is
        resolved against the local ``calendar_events_sync`` mapping (events
        with no mapping are out of scope — not everything on a user's
        calendar is task-linked):

        - Google-side deletion (``status: "cancelled"``) -> the mapping is
          always retired (soft-deleted); the mapped task is ALSO marked
          complete via ``TaskService.complete()`` when
          ``settings.google_calendar_inbound_delete_completes_task`` is True
          (default) and the task isn't already complete.
        - Google-side update -> most-recent-wins: compare the Google event's
          ``updated`` timestamp against ``task.updated_at``. Google newer ->
          apply (``due_at``) via ``TaskService.update()``. Task newer ->
          skip (outbound will reconcile on its own next enqueue). Whenever
          the task has ALSO changed since the mapping's own ``updated_at``
          (both sides touched since the last known sync point), this is
          logged as a CONFLICT (``logger.warning`` with task_id/
          google_event_id/winner — never tokens, H2) regardless of who wins.

        A connection whose poll raises ``GoogleCalendarAuthError`` even after
        an explicit forced-refresh retry (``_force_refresh_access_token``) is
        treated as a persistent revocation: auto-disconnected
        (``status='disconnected'``, tokens nulled, row retained — D4) and
        notified via the ``calendar.disconnected`` event kind (T12),
        idempotently (a connection already ``disconnected`` is never
        re-notified). H2 applies on this path too — only ids/status are
        logged, never a token value.

        One connection's unexpected failure never aborts the whole sweep
        (caught + logged; the loop continues to the next connection).

        Returns
        -------
        A ``(new_notification_ids, spawn_candidates)`` tuple:

        - ``new_notification_ids`` — the ids of any newly-created
          ``calendar.disconnected`` notifications (empty unless a connection
          was disconnected on this sweep).
        - ``spawn_candidates`` — ``(task_id, workspace_id, organization_id)``
          for any task that was just completed via an inbound Google
          Calendar deletion AND is an active recurring series eligible for
          ``completed_at``-anchored spawning (review-gate FIX 2 — without
          this, completing a recurring task by deleting its Google event
          silently killed the series; see ``_handle_inbound_deletion``).

        Both mirror ``TaskService.update()`` returning
        ``(task, new_notification_ids)`` for the same reason: this service
        method never enqueues Celery tasks itself; only the caller, which
        owns the transaction boundary, may call ``enqueue_fanout(...)`` /
        ``enqueue_spawn_next_occurrence(...)`` POST-COMMIT.
        """
        if not self._settings.google_calendar_enabled:
            return [], []

        new_notification_ids: list[uuid.UUID] = []
        spawn_candidates: list[SpawnCandidate] = []
        connections = await self._connections.list_connected(provider=GOOGLE_CALENDAR_PROVIDER)
        for connection in connections:
            try:
                notif_ids, candidates = await self._poll_connection_inbound(connection)
                new_notification_ids.extend(notif_ids)
                spawn_candidates.extend(candidates)
            except Exception:  # noqa: BLE001 — one connection's failure must not abort the sweep
                logger.exception(
                    "calendar_sync: inbound poll failed unexpectedly for user=%s "
                    "(continuing sweep)",
                    connection.user_id,
                )
        return new_notification_ids, spawn_candidates

    async def _poll_connection_inbound(
        self, connection: CalendarConnection
    ) -> tuple[list[uuid.UUID], list[SpawnCandidate]]:
        """Reconcile ONE connected user's Google Calendar against local mappings.

        Returns ``(new_notification_ids, spawn_candidates)`` — see
        :meth:`poll_inbound`.
        """
        user_id = connection.user_id

        try:
            access_token = await self._ensure_fresh_access_token(connection)
        except GoogleCalendarAuthError:
            # The refresh attempt itself 401'd — the refresh token is ALSO
            # invalid/revoked. That already IS "a refresh attempt" per the
            # auto-disconnect DoD — persistent, disconnect immediately.
            return await self._auto_disconnect(connection), []
        except AppError:
            # No refresh token available at all (E_CALENDAR_TOKEN_EXPIRED) —
            # cannot proceed this cycle. Distinct from a confirmed Google-side
            # revocation, so leave the connection as-is for the next poll.
            logger.warning(
                "calendar_sync: inbound poll skipped user=%s — access token expired "
                "and no refresh token is available",
                user_id,
            )
            return [], []

        client = get_google_calendar_client()

        try:
            events, next_sync_token = await self._list_changes_for_connection(
                client, access_token, connection
            )
        except GoogleCalendarAuthError:
            # The access token Google just rejected still looked unexpired
            # locally (our ``token_expires_at`` didn't catch it) — force ONE
            # explicit refresh + retry before treating this as persistent.
            try:
                access_token = await self._force_refresh_access_token(connection)
            except GoogleCalendarAuthError:
                return await self._auto_disconnect(connection), []
            try:
                events, next_sync_token = await self._list_changes_for_connection(
                    client, access_token, connection
                )
            except GoogleCalendarAuthError:
                return await self._auto_disconnect(connection), []

        spawn_candidates: list[SpawnCandidate] = []
        for event in events:
            candidate = await self._reconcile_inbound_event(connection, event)
            if candidate is not None:
                spawn_candidates.append(candidate)

        await self._touch_connection(
            connection,
            status="connected",
            sync_token=next_sync_token or connection.sync_token,
            last_synced_at=datetime.datetime.now(datetime.UTC),
            last_error=None,
        )
        return [], spawn_candidates

    async def _list_changes_for_connection(
        self,
        client: GoogleCalendarClient,
        access_token: str,
        connection: CalendarConnection,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """``list_changes`` with a single 410 (expired syncToken) -> full-resync retry."""
        try:
            return await client.list_changes(
                access_token,
                GOOGLE_CALENDAR_ID,
                sync_token=connection.sync_token,
                updated_min=(
                    None
                    if connection.sync_token
                    else (
                        connection.last_synced_at
                        or (datetime.datetime.now(datetime.UTC) - _INITIAL_SYNC_LOOKBACK)
                    )
                ),
            )
        except GoogleCalendarSyncTokenExpiredError:
            logger.warning(
                "calendar_sync: inbound sync_token expired for user=%s — performing "
                "a full resync",
                connection.user_id,
            )
            return await client.list_changes(
                access_token, GOOGLE_CALENDAR_ID, sync_token=None, updated_min=None
            )

    async def _reconcile_inbound_event(
        self, connection: CalendarConnection, event: dict[str, Any]
    ) -> SpawnCandidate | None:
        """Resolve one changed Google event against its local task mapping, if any.

        Returns a :data:`SpawnCandidate` when this event was an inbound
        deletion that completed an active recurring series (see
        ``_handle_inbound_deletion``) — ``None`` otherwise.
        """
        google_event_id = event.get("id")
        if not google_event_id:
            return None  # defensive — Google always sends an id; never trust blindly

        mapping = await self._event_sync.get_mapping_by_google_event_id(
            google_event_id=google_event_id, user_id=connection.user_id
        )
        if mapping is None:
            return None  # not a task-linked event — out of scope for two-way sync

        from app.modules.task.service import TaskService  # noqa: PLC0415 — cross-module seam

        task_svc = TaskService(self._session)
        try:
            task = await task_svc.get(mapping.task_id, workspace_id=mapping.workspace_id)
        except AppError as exc:
            if exc.status_code != 404:
                raise
            # Task already gone locally — retire the stale mapping so a
            # future re-create doesn't collide with it.
            await self._event_sync.soft_delete_mapping(mapping)
            return None

        if event.get("status") == "cancelled":
            return await self._handle_inbound_deletion(task_svc, task=task, mapping=mapping)

        await self._handle_inbound_update(task_svc, task=task, mapping=mapping, event=event)
        return None

    async def _handle_inbound_deletion(
        self,
        task_svc: Any,
        *,
        task: Any,
        mapping: CalendarEventSync,
    ) -> SpawnCandidate | None:
        """Google-side event deleted -> retire the mapping (+ optionally complete the task).

        Returns a :data:`SpawnCandidate` (review-gate FIX 2) when the task
        was JUST auto-completed by this call AND is an active recurring
        series eligible for ``completed_at``-anchored spawning — the same
        gate the task API's ``complete_task`` route applies before calling
        ``enqueue_spawn_next_occurrence`` (see
        ``app/modules/task/api/internal.py``). ``TaskService.complete()`` —
        unlike the API route — never enqueues the spawn worker itself, so
        without this the series would silently die whenever its instance is
        completed by deleting the Google event instead of via the API.
        Returns ``None`` on every other path (already completed, complete()
        blocked by an ``AppError``, non-recurring, disabled, or
        ``due_at``-anchored). The caller (``poll_inbound``) threads this back
        up so the WORKER can enqueue POST-COMMIT — never from inside the open
        transaction.
        """
        spawn_candidate: SpawnCandidate | None = None
        if (
            self._settings.google_calendar_inbound_delete_completes_task
            and task.completed_at is None
        ):
            try:
                completed_task = await task_svc.complete(
                    task.id, workspace_id=mapping.workspace_id, is_manager=True
                )
                if (
                    completed_task.recurring_rule
                    and completed_task.recurrence_enabled
                    and completed_task.recurrence_spawn_on == "completed_at"
                ):
                    spawn_candidate = (
                        completed_task.id,
                        mapping.workspace_id,
                        mapping.organization_id,
                    )
            except AppError as exc:
                # A running timer or a pipeline with no terminal 'Done' stage
                # can block complete() — never let that abort the sweep; the
                # mapping is retired below regardless so we stop tracking a
                # Google event that no longer exists.
                logger.warning(
                    "calendar_sync: inbound deletion could not auto-complete "
                    "task_id=%s (%s) — mapping retired anyway",
                    task.id,
                    exc.code,
                )
        await self._event_sync.soft_delete_mapping(mapping)
        return spawn_candidate

    async def _handle_inbound_update(
        self,
        task_svc: Any,
        *,
        task: Any,
        mapping: CalendarEventSync,
        event: dict[str, Any],
    ) -> None:
        """Most-recent-wins reconciliation for a non-deleted Google-side change."""
        google_updated = self._parse_google_updated(event)
        local_changed_since_sync = task.updated_at > mapping.updated_at

        if local_changed_since_sync:
            # Both sides touched since the last known sync point — CONFLICT.
            # Resolved most-recent-wins below; logged here regardless of
            # winner (H2: task_id + google_event_id + winner only, no tokens).
            winner = "google" if google_updated > task.updated_at else "task"
            logger.warning(
                "calendar_sync: inbound conflict task_id=%s google_event_id=%s winner=%s",
                task.id,
                mapping.google_event_id,
                winner,
            )
        else:
            winner = "google"

        if winner == "task":
            return  # local wins — outbound sync will push OUR state to Google

        due_at = self._parse_event_due_at(event)
        if due_at is not None and due_at != task.due_at:
            from app.modules.task.schemas import TaskUpdateIn  # noqa: PLC0415

            await task_svc.update(
                task.id,
                TaskUpdateIn(due_at=due_at),
                workspace_id=mapping.workspace_id,
                is_manager=True,
            )

        # Advance the mapping's sync point (bumps updated_at) so the NEXT
        # poll's conflict check compares against this reconciliation, not a
        # stale one. last_synced_hash is passed through UNCHANGED — see
        # upsert_mapping's ON-CONFLICT-clobber note on sync_outbound.
        await self._event_sync.upsert_mapping(
            organization_id=mapping.organization_id,
            workspace_id=mapping.workspace_id,
            user_id=mapping.user_id,
            task_id=mapping.task_id,
            status="synced",
            google_event_id=mapping.google_event_id,
            etag=event.get("etag"),
            last_synced_hash=mapping.last_synced_hash,
        )

    @staticmethod
    def _parse_google_updated(event: dict[str, Any]) -> datetime.datetime:
        raw = event.get("updated")
        if not raw:
            # Google always sends `updated`; this fallback only guards a
            # malformed/mocked payload — "just now" never wins a conflict it
            # has no real evidence for.
            return datetime.datetime.now(datetime.UTC)
        return datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))

    @staticmethod
    def _parse_event_due_at(event: dict[str, Any]) -> datetime.datetime | None:
        start = event.get("start") or {}
        raw = start.get("dateTime")
        if not raw:
            return None  # all-day (date-only) events aren't a task due_at instant
        return datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))

    async def _force_refresh_access_token(self, connection: CalendarConnection) -> str:
        """Force a token refresh regardless of the cached ``token_expires_at``.

        Poll-time 401 retry path ONLY: Google may reject an access token our
        own ``token_expires_at`` still considers valid (the grant can be
        revoked mid-lifetime). Raises ``GoogleCalendarAuthError`` when the
        refresh itself 401s (the refresh token is ALSO invalid/revoked) — the
        caller treats that as persistent and auto-disconnects. H2: decrypted
        tokens never leave this method except as the in-memory return value.
        """
        if not connection.refresh_token_encrypted:
            raise GoogleCalendarAuthError(
                "no refresh token available to retry an inbound poll 401"
            )
        crypto = self._token_crypto()
        refresh_token = crypto.decrypt(connection.refresh_token_encrypted)
        client = get_google_calendar_client()
        tokens = await client.refresh_access_token(refresh_token)

        access_token_encrypted = crypto.encrypt(tokens.access_token)
        refresh_token_encrypted = (
            crypto.encrypt(tokens.refresh_token)
            if tokens.refresh_token is not None
            else connection.refresh_token_encrypted
        )
        await self._touch_connection(
            connection,
            access_token_encrypted=access_token_encrypted,
            refresh_token_encrypted=refresh_token_encrypted,
            token_expires_at=tokens.expires_at,
            last_error=None,
        )
        return str(tokens.access_token)

    async def _auto_disconnect(self, connection: CalendarConnection) -> list[uuid.UUID]:
        """Persistent Google 401 -> disconnect + notify (idempotent, H2-safe).

        Returns newly-created notification ids (empty when the connection was
        already ``disconnected`` — never re-notify).
        """
        if connection.status == "disconnected":
            return []  # already handled on a prior sweep — idempotent, no re-notify

        logger.warning(
            "calendar_sync: persistent Google Calendar auth failure user=%s — "
            "auto-disconnecting (revoked or invalid credentials)",
            connection.user_id,
        )
        await self._touch_connection(
            connection,
            status="disconnected",
            access_token_encrypted=None,
            refresh_token_encrypted=None,
            last_error="Google Calendar access was revoked or expired; please reconnect.",
        )
        return await self._notify_calendar_disconnected(connection.user_id)

    async def _notify_calendar_disconnected(self, user_id: uuid.UUID) -> list[uuid.UUID]:
        """Fire the ``calendar.disconnected`` notification (in-app + email).

        ``calendar_connections`` is USER-scoped-global (R1) — the connection
        itself carries no workspace context, so the workspace(s) to attach a
        notification row to (``notifications.workspace_id`` is NOT NULL) are
        resolved from the calendar module's OWN data: every workspace where
        this user has (or had) a task synced to their Google Calendar. If the
        user never had a single calendar-synced task there is nothing to
        resolve — the disconnect has already happened regardless; this is a
        presentation-only gap, logged and swallowed.
        """
        workspace_ids = await self._event_sync.list_distinct_workspace_ids_for_user(
            user_id=user_id
        )
        if not workspace_ids:
            logger.warning(
                "calendar_sync: user=%s auto-disconnected but has no calendar-synced "
                "workspace to notify into (skipping notification)",
                user_id,
            )
            return []

        from app.modules.notification.service import NotificationService  # noqa: PLC0415

        notif_svc = NotificationService(self._session)
        new_ids: list[uuid.UUID] = []
        for workspace_id in workspace_ids:
            ids = await notif_svc.create(
                event_kind="calendar.disconnected",
                payload={"reason": "Google Calendar access was revoked or expired."},
                recipients=[user_id],
                channels=["in_app", "email"],
                dedup_key=f"calendar.disconnected:{user_id}:{workspace_id}",
                workspace_id=workspace_id,
                deep_link="/settings/profile",
            )
            new_ids.extend(ids)
        return new_ids

    async def _touch_connection(
        self,
        connection: CalendarConnection,
        **overrides: Any,
    ) -> CalendarConnection:
        """Persist connection fields, defaulting every column to ITS CURRENT value.

        ``upsert_connection``'s ON CONFLICT clobbers any column not
        explicitly supplied (see ``_ensure_fresh_access_token``'s docstring)
        — every ``poll_inbound()`` call site MUST go through this helper
        instead of calling ``upsert_connection`` directly, or it will
        silently wipe unrelated connection state (notably the token columns,
        which H2 depends on never being clobbered by an unrelated
        status/sync_token write).
        """
        fields: dict[str, Any] = {
            "status": connection.status,
            "scopes": connection.scopes,
            "access_token_encrypted": connection.access_token_encrypted,
            "refresh_token_encrypted": connection.refresh_token_encrypted,
            "token_expires_at": connection.token_expires_at,
            "sync_token": connection.sync_token,
            "channel_id": connection.channel_id,
            "channel_expiration": connection.channel_expiration,
            "last_error": connection.last_error,
            "last_synced_at": connection.last_synced_at,
        }
        fields.update(overrides)
        updated = await self._connections.upsert_connection(
            user_id=connection.user_id,
            provider=connection.provider,
            **fields,
        )
        connection.status = updated.status
        connection.scopes = updated.scopes
        connection.access_token_encrypted = updated.access_token_encrypted
        connection.refresh_token_encrypted = updated.refresh_token_encrypted
        connection.token_expires_at = updated.token_expires_at
        connection.sync_token = updated.sync_token
        connection.channel_id = updated.channel_id
        connection.channel_expiration = updated.channel_expiration
        connection.last_error = updated.last_error
        connection.last_synced_at = updated.last_synced_at
        return updated

    # ------------------------------------------------------------------
    # Admin trigger (T11)
    # ------------------------------------------------------------------

    async def admin_trigger(
        self,
        *,
        workspace_id: uuid.UUID,
    ) -> CalendarAdminSyncResponse:
        """Enqueue an inbound poll + outbound reconcile for *workspace_id*.

        The route (``POST /api/internal/calendar/jobs/sync``) is guarded by
        the ``manage:integration:workspace`` permission (P1) — this method
        assumes the caller has already been authorized and just does the
        enqueue. 422s via ``_require_calendar_enabled()`` when Google
        Calendar sync is not configured (P1's gate applies to admin jobs).

        Enqueues TWO kinds of Celery jobs, ENQUEUE-ONLY (never runs either
        synchronously):

        1. ONE global ``calendar.poll_calendar_inbound`` sweep (the same task
           the beat schedule fires every 10 minutes — see
           ``app/workers/schedules.py``). This sweep is not workspace-scoped
           by design (it iterates every connected user's calendar; see
           ``CalendarService.poll_inbound``), so the admin trigger cannot
           narrow it further — it forces an out-of-band run of the same job.
        2. ONE ``calendar.sync_task_outbound`` reconcile per LIVE
           ``calendar_events_sync`` mapping in *workspace_id*
           (``CalendarEventSyncRepository.list_for_workspace`` — a normal
           per-request session, explicitly filtered by ``workspace_id``, so
           this half of the sweep IS bounded to the caller's workspace).
           Enqueued via the existing ``enqueue_task_sync`` helper (never
           rewritten — see ``app/workers/tasks/calendar_sync.py``), passing
           each mapping's own ``task_id``/``workspace_id``/``organization_id``
           plus its ``user_id`` as the optional ``assignee_user_id`` fallback
           (harmless when the task is still live: ``sync_outbound`` always
           re-resolves the assignee fresh from the task in that case).

        Both imports are local (``PLC0415``) to avoid a circular import —
        ``app/workers/tasks/calendar_sync.py`` imports ``CalendarService``
        from this module at its own top level.
        """
        self._require_calendar_enabled()

        from app.workers.tasks.calendar_sync import (  # noqa: PLC0415
            enqueue_task_sync,
            poll_calendar_inbound,
        )

        poll_calendar_inbound.delay()

        mappings = await self._event_sync.list_for_workspace(workspace_id=workspace_id)
        for mapping in mappings:
            enqueue_task_sync(
                mapping.task_id,
                mapping.workspace_id,
                mapping.organization_id,
                assignee_user_id=mapping.user_id,
            )

        return CalendarAdminSyncResponse(
            inbound_poll_enqueued=True,
            outbound_reconcile_enqueued=len(mappings),
        )
