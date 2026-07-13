from __future__ import annotations

import base64
import datetime
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

import bleach
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.schemas import AggregationSpec, AggRow, AggTotals
from app.modules.activity.models import Activity
from app.modules.activity.repository import ActivityRepository
from app.modules.activity.schemas import (
    ActivityActorOut,
    ActivityCreateIn,
    ActivityListOut,
    ActivityOut,
    InboundEmailIn,
)
from app.modules.attachment.schemas import AttachIn
from app.modules.attachment.service import AttachmentService
from app.modules.auth.models import User
from app.modules.organization.membership_service import MembershipService

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = logging.getLogger(__name__)

_ALLOWED_TAGS = ["b", "i", "u", "em", "strong", "a", "br", "ul", "ol", "li", "p"]
_ALLOWED_ATTRS = {"a": ["href", "title", "rel"]}

_PARENT_TABLE = {
    "lead": "leads",
    "account": "accounts",
    "deal": "deals",
    "task": "tasks",
}

# Tables that actually carry a last_activity_at column.
# "task" / "tasks" has no such column — touching it would raise UndefinedColumn.
_LAST_ACTIVITY_TABLE = {
    "lead": "leads",
    "account": "accounts",
    "deal": "deals",
}

# Regex to capture @token mentions (word characters, dot, hyphen — no spaces).
_MENTION_RE = re.compile(r"@([\w.\-]+)")

# Regex to extract candidate email addresses from arbitrary text.
_EMAIL_RE = re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+")

# SPF/DKIM verdict strings that cause rejection (T17).
# "fail" and "softfail" are treated as hard rejections.
# "pass", "neutral", "none", None, and any unknown value are accepted.
_REJECT_VERDICTS: frozenset[str] = frozenset({"fail", "softfail"})


def _sanitize(html: str | None) -> str | None:
    """Strip unsafe HTML while preserving benign formatting.

    Explicitly allows only http/https/mailto link protocols so that
    javascript: hrefs and data: URIs are stripped. bleach.clean also removes
    event-handler attributes (onerror=, onclick= etc.) because only
    _ALLOWED_ATTRS entries are kept when strip=True.
    """
    if not html:
        return html
    return bleach.clean(
        html,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRS,
        protocols=["http", "https", "mailto"],
        strip=True,
    )


def _strip_tags_to_text(html: str) -> str:
    """Convert HTML to plain text by stripping all tags (T16 fallback).

    Uses bleach.clean with an empty allowed-tags list and strip=True, which
    collapses all markup to raw text content. This gives us a readable plain-
    text fallback when no text/plain part is available.
    """
    return bleach.clean(html, tags=[], attributes={}, strip=True)


async def _notify_mention_in_note(
    session: AsyncSession,
    *,
    activity: Activity,
    mentions: list[str],
    actor_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Create a mention_in_note notification for each mentioned user.

    Excludes the actor (no self-notification when someone @mentions themselves).
    Returns the list of newly-inserted notification ids (may be empty).
    Uses NotificationService (service surface only — no direct ORM/repo imports),
    mirroring the task.assigned producer in app/modules/task/service.py.
    """
    recipients: list[uuid.UUID] = []
    for raw_id in mentions:
        uid = uuid.UUID(raw_id)
        if uid != actor_id:
            recipients.append(uid)
    if not recipients:
        return []

    from app.modules.notification.service import NotificationService  # noqa: PLC0415

    notif_svc = NotificationService(session)
    table = _PARENT_TABLE.get(activity.parent_kind)
    deep_link = f"/{table}/{activity.parent_id}" if table and activity.parent_id else None

    return await notif_svc.create(
        event_kind="mention_in_note",
        payload={
            "activity_id": str(activity.id),
            "parent_kind": activity.parent_kind,
            "parent_id": str(activity.parent_id) if activity.parent_id else None,
            "mentioned_by": str(actor_id),
        },
        recipients=recipients,
        channels=["in_app", "email"],
        dedup_key=f"mention_in_note:{activity.id}",
        workspace_id=workspace_id,
        deep_link=deep_link,
    )


class ActivityService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = ActivityRepository(session)
        self._session = session
        self._membership_svc = MembershipService(session)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _check_parent_exists(
        self,
        parent_kind: str,
        parent_id: uuid.UUID | None,
        workspace_id: uuid.UUID,
    ) -> None:
        """Raise AppError(422) when the parent record does not exist in this workspace.

        The special case parent_kind="unmatched" (no parent_id) intentionally
        skips the check — the record may not be linkable to any parent yet.
        """
        if parent_kind == "unmatched" or parent_id is None:
            return
        table = _PARENT_TABLE.get(parent_kind)
        if table is None:
            # Unknown kind — schema validation should have caught this already,
            # but we guard here defensively.
            raise AppError(
                "E_INVALID_PARENT_KIND",
                f"Unsupported parent_kind: {parent_kind!r}",
                status_code=422,
            )
        result = await self._session.execute(
            text(
                f"SELECT 1 FROM {table} WHERE id = :id"
                " AND workspace_id = :ws AND deleted_at IS NULL"
            ),
            {"id": str(parent_id), "ws": str(workspace_id)},
        )
        if result.fetchone() is None:
            raise AppError(
                "E_INVALID_PARENT",
                f"{parent_kind} with id {parent_id} not found in workspace",
                status_code=422,
            )

    async def _resolve_mentions(
        self,
        body: str | None,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> list[str]:
        """Parse @token mentions and resolve against workspace members.

        Returns a list of user_id strings for tokens that match a member's
        email local-part (case-insensitive). Unresolvable tokens are dropped
        silently.

        ADR-0001: goes via MembershipService surface, not org models directly.
        """
        if not body:
            return []
        tokens = {m.lower() for m in _MENTION_RE.findall(body)}
        if not tokens:
            return []

        member_list = await self._membership_svc.list_members(
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
        resolved: list[str] = []
        for member in member_list.members:
            local_part = member.email.split("@")[0].lower()
            if local_part in tokens:
                resolved.append(str(member.user_id))
        return resolved

    async def serialize_one(self, activity: Activity) -> ActivityOut:
        """Serialize a single activity with its actor resolved (for create/edit)."""
        items = await self._serialize_with_actors([activity])
        return items[0]

    async def _serialize_with_actors(
        self, rows: list[Activity]
    ) -> list[ActivityOut]:
        """Batch-resolve actor users and embed them in the ActivityOut items.

        A single query loads all distinct actor_user_ids referenced by the
        rows, so the timeline can show real names instead of raw user ids.
        """
        actor_ids = {r.actor_user_id for r in rows if r.actor_user_id}
        actors: dict[uuid.UUID, ActivityActorOut] = {}
        if actor_ids:
            result = await self._session.execute(
                select(User.id, User.full_name, User.email).where(
                    User.id.in_(actor_ids)
                )
            )
            for row in result.all():
                actors[row.id] = ActivityActorOut(
                    id=row.id, full_name=row.full_name, email=row.email
                )

        items: list[ActivityOut] = []
        for r in rows:
            out = ActivityOut.model_validate(r)
            if r.actor_user_id:
                out.actor = actors.get(r.actor_user_id)
            items.append(out)
        return items

    async def recent(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 10,
    ) -> list[ActivityOut]:
        """Return the latest activities for the workspace, newest-first.

        Delegates to the repository (workspace-scoped, RLS-enforced) and
        serializes via the standard ActivityOut schema with actor resolution.
        """
        rows = await self._repo.recent(workspace_id=workspace_id, limit=limit)
        return await self._serialize_with_actors(rows)

    async def count_inbound_emails(self, *, workspace_id: uuid.UUID) -> int:
        """Return the count of non-deleted inbound email activities.

        Used by GetStartedService (EPIC-16, STORY-060) for the connect-inbox
        milestone. Delegates to the repository (workspace-scoped, RLS-enforced).
        """
        return await self._repo.count_inbound_emails(workspace_id=workspace_id)

    async def list_for_record(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
        kind: str | None = None,
        cursor: str | None = None,
        offset: int | None = None,
        limit: int = 50,
    ) -> ActivityListOut:
        rows, next_cursor = await self._repo.list(
            workspace_id=workspace_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            kind=kind,
            cursor=cursor,
            offset=offset,
            limit=limit,
        )
        total = await self._repo.count(
            workspace_id=workspace_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            kind=kind,
        )
        return ActivityListOut(
            items=await self._serialize_with_actors(rows),
            next_cursor=next_cursor,
            total=total,
        )

    async def list_unmatched(
        self,
        *,
        workspace_id: uuid.UUID,
        cursor: str | None = None,
        limit: int = 50,
    ) -> ActivityListOut:
        """List workspace-wide unmatched inbound activities for the /inbox queue."""
        rows, next_cursor = await self._repo.list_unmatched(
            workspace_id=workspace_id,
            cursor=cursor,
            limit=limit,
        )
        total = await self._repo.count_unmatched(workspace_id=workspace_id)
        return ActivityListOut(
            items=await self._serialize_with_actors(rows),
            next_cursor=next_cursor,
            total=total,
        )

    async def create_note(
        self,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
        body: str,
        occurred_at: datetime.datetime | None = None,
    ) -> tuple[Activity, list[uuid.UUID]]:
        """Create a note activity and notify any @mentioned users.

        Returns (activity, new_notification_ids). new_notification_ids may be
        empty. Callers MUST enqueue fanout POST-COMMIT by calling
        notification.service.enqueue_fanout(new_notification_ids).
        """
        # T1: validate parent exists (workspace-scoped, non-FK polymorphic)
        await self._check_parent_exists(parent_kind, parent_id, workspace_id)

        clean_body = _sanitize(body)

        # T3: resolve @mention tokens against workspace members
        mentions = await self._resolve_mentions(clean_body, workspace_id, organization_id)
        # Always store mentions list (empty or not) so payload shape is consistent
        # with create_activity note path which always sets merged_payload["mentions"].
        note_payload: dict[str, Any] = {"mentions": mentions}

        activity = await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            actor_user_id=actor_user_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            kind="note",
            body=clean_body,
            payload=note_payload,
            occurred_at=occurred_at or datetime.datetime.now(datetime.UTC),
        )
        await self._update_last_activity(parent_kind, parent_id, workspace_id)

        new_notif_ids = await _notify_mention_in_note(
            self._session,
            activity=activity,
            mentions=mentions,
            actor_id=actor_user_id,
            workspace_id=workspace_id,
        )
        return activity, new_notif_ids

    async def create_activity(
        self,
        payload: ActivityCreateIn,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID,
    ) -> tuple[Activity, list[uuid.UUID]]:
        """Create an activity and, for note-kind bodies, notify @mentioned users.

        Returns (activity, new_notification_ids). new_notification_ids may be
        empty. Callers MUST enqueue fanout POST-COMMIT by calling
        notification.service.enqueue_fanout(new_notification_ids).
        """
        # T1: validate parent exists (workspace-scoped, non-FK polymorphic)
        await self._check_parent_exists(payload.parent_kind, payload.parent_id, workspace_id)

        body = _sanitize(payload.body)
        occurred_at = payload.occurred_at or datetime.datetime.now(datetime.UTC)

        # T3: merge @mention user_ids into payload.mentions for note-kind activities
        merged_payload: dict[str, Any] | None = dict(payload.payload) if payload.payload else {}
        mentions: list[str] = []
        if payload.kind == "note":
            mentions = await self._resolve_mentions(body, workspace_id, organization_id)
            merged_payload["mentions"] = mentions
        if not merged_payload:
            merged_payload = None

        activity = await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            actor_user_id=actor_user_id,
            parent_kind=payload.parent_kind,
            parent_id=payload.parent_id,
            kind=payload.kind,
            direction=payload.direction,
            subject=payload.subject,
            body=body,
            payload=merged_payload,
            occurred_at=occurred_at,
        )
        if payload.parent_id:
            await self._update_last_activity(payload.parent_kind, payload.parent_id, workspace_id)

        new_notif_ids = await _notify_mention_in_note(
            self._session,
            activity=activity,
            mentions=mentions,
            actor_id=actor_user_id,
            workspace_id=workspace_id,
        )
        return activity, new_notif_ids

    async def edit_note(
        self,
        activity_id: uuid.UUID,
        body: str,
        *,
        workspace_id: uuid.UUID,
    ) -> Activity:
        activity = await self._repo.get(activity_id, workspace_id=workspace_id)
        if activity is None:
            raise AppError("E_NOT_FOUND", "Activity not found", status_code=404)
        if activity.kind != "note":
            raise AppError("E_CONFLICT", "Only notes can be edited", status_code=409)
        return await self._repo.update_body(activity, _sanitize(body) or "")

    async def delete_activity(
        self, activity_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> None:
        activity = await self._repo.get(activity_id, workspace_id=workspace_id)
        if activity is None:
            raise AppError("E_NOT_FOUND", "Activity not found", status_code=404)
        await self._repo.soft_delete(activity)

    async def create_inbound_email(
        self,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        payload: InboundEmailIn,
        redis: Redis | None = None,
    ) -> dict[str, Any]:
        """Process an inbound email webhook payload.

        Returns a response dict rather than an Activity so the endpoint can
        include rejection responses without creating DB records.

        RLS note: the calling endpoint MUST call apply_session_rls() BEFORE
        invoking this method (T-RLS). All DB reads/writes here inherit the
        session-local tenant context established by the endpoint.

        SPF/DKIM rejection (T17):
            Verdicts in _REJECT_VERDICTS ("fail", "softfail") cause immediate
            rejection. The provider receives HTTP 200 with
            {"status": "rejected", "reason": "spf_fail"|"dkim_fail"} so it
            does NOT retry. A non-2xx response from our endpoint would trigger
            provider retries, which we want to avoid for security failures.

        Rate-limit rejection (T19):
            Redis key `inbound:rl:{workspace_id}:{from_addr}` is incremented
            per call with TTL=inbound_rate_limit_window_seconds. When the
            counter exceeds inbound_rate_limit_max the message is rejected.
            A separate `inbound:spam:{workspace_id}:{from_addr}` counter with
            a longer TTL tracks persistent spammers; exceeding
            inbound_spam_threshold sets a disable flag and rejects.

        Returns one of:
            {"status": "ok", "id": "<activity-uuid>", "parent_kind": "<kind>"}
            {"status": "rejected", "reason": "<reason>"}
        """
        settings = get_settings()
        from_addr = payload.from_ or ""

        # ------------------------------------------------------------------
        # T17 — SPF / DKIM verdict check
        # Reject hard on "fail" or "softfail" for either check.
        # ------------------------------------------------------------------
        spf = (payload.spf_result or "").lower().strip()
        dkim = (payload.dkim_result or "").lower().strip()
        if spf in _REJECT_VERDICTS:
            logger.warning(
                "Inbound email rejected: SPF fail",
                extra={
                    "workspace_id": str(workspace_id),
                    "from": from_addr,
                    "spf": spf,
                    "dkim": dkim,
                    "message_id": payload.headers.message_id if payload.headers else None,
                },
            )
            return {"status": "rejected", "reason": "spf_fail"}
        if dkim in _REJECT_VERDICTS:
            logger.warning(
                "Inbound email rejected: DKIM fail",
                extra={
                    "workspace_id": str(workspace_id),
                    "from": from_addr,
                    "spf": spf,
                    "dkim": dkim,
                    "message_id": payload.headers.message_id if payload.headers else None,
                },
            )
            return {"status": "rejected", "reason": "dkim_fail"}

        # ------------------------------------------------------------------
        # T19 — Redis rate-limiting (burst + spam auto-disable)
        # Redis is optional; if unavailable or None we skip rate-limiting
        # gracefully (fail-open policy — never block legitimate mail because
        # Redis is down).
        # ------------------------------------------------------------------
        if redis is not None and from_addr:
            try:
                rl_key = f"inbound:rl:{workspace_id}:{from_addr}"
                spam_key = f"inbound:spam:{workspace_id}:{from_addr}"
                disable_key = f"inbound:disabled:{workspace_id}:{from_addr}"

                # Check auto-disable flag first (set once spam threshold crossed)
                is_disabled = await redis.get(disable_key)
                if is_disabled:
                    logger.warning(
                        "Inbound email rejected: sender auto-disabled (spam)",
                        extra={"workspace_id": str(workspace_id), "from": from_addr},
                    )
                    return {"status": "rejected", "reason": "sender_disabled"}

                # Burst window counter
                rl_count = await redis.incr(rl_key)
                if rl_count == 1:
                    await redis.expire(rl_key, settings.inbound_rate_limit_window_seconds)
                if rl_count > settings.inbound_rate_limit_max:
                    logger.warning(
                        "Inbound email rejected: rate limit exceeded",
                        extra={
                            "workspace_id": str(workspace_id),
                            "from": from_addr,
                            "count": rl_count,
                        },
                    )
                    return {"status": "rejected", "reason": "rate_limit_exceeded"}

                # Long-window spam counter
                spam_count = await redis.incr(spam_key)
                if spam_count == 1:
                    await redis.expire(spam_key, settings.inbound_spam_window_seconds)
                if spam_count > settings.inbound_spam_threshold:
                    # Set a persistent disable flag (1-day TTL; operator can clear)
                    await redis.set(disable_key, "1", ex=86400)
                    logger.warning(
                        "Inbound email: sender auto-disabled after spam threshold",
                        extra={
                            "workspace_id": str(workspace_id),
                            "from": from_addr,
                            "spam_count": spam_count,
                        },
                    )
                    return {"status": "rejected", "reason": "sender_disabled"}

            except Exception as redis_exc:
                # Fail-open: log and continue so a Redis blip doesn't drop mail.
                logger.error(
                    "Redis error during inbound rate-limit check; skipping: %s",
                    redis_exc,
                    extra={"workspace_id": str(workspace_id), "from": from_addr},
                )

        # ------------------------------------------------------------------
        # T16 — Body extraction / MIME hardening
        # Prefer text/plain. When only HTML is present, sanitize AND produce
        # a stripped-text fallback so body is never raw hostile HTML.
        # ------------------------------------------------------------------
        body_text: str
        if payload.text:
            body_text = payload.text
        elif payload.html:
            # Sanitize and also strip to plain text so consumers always see
            # readable content even when text/plain is absent.
            body_text = _strip_tags_to_text(payload.html)
        else:
            body_text = ""

        # ------------------------------------------------------------------
        # T15 — Match priority (all workspace-scoped)
        # Priority order:
        #   1. Email address found in From/Subject/Body → match to lead
        #   2. In-Reply-To / References header matches prior email activity
        #   3. Unmatched
        # ------------------------------------------------------------------
        parent_kind = "unmatched"
        parent_id: uuid.UUID | None = None

        # Collect all candidate email addresses from all fields
        candidate_emails: list[str] = []
        for field_text in (from_addr, payload.subject or "", body_text):
            candidate_emails.extend(_EMAIL_RE.findall(field_text))
        unique_emails = list({e.lower() for e in candidate_emails if e})

        if unique_emails:
            # Build a parameterised IN clause (SQLAlchemy text() safe approach:
            # pass as a comma-joined string and use = ANY(:arr) with asyncpg).
            placeholders = ", ".join(f":e{i}" for i, _ in enumerate(unique_emails))
            bind = {f"e{i}": e for i, e in enumerate(unique_emails)}
            bind["ws"] = str(workspace_id)
            result = await self._session.execute(
                text(
                    f"SELECT id FROM leads WHERE workspace_id = :ws"
                    f" AND lower(email) IN ({placeholders})"
                    f" AND deleted_at IS NULL LIMIT 1"
                ),
                bind,
            )
            row = result.fetchone()
            if row:
                parent_kind = "lead"
                parent_id = uuid.UUID(str(row[0]))

        # Priority 2: thread-id matching via In-Reply-To / References (T15)
        if parent_kind == "unmatched" and payload.headers:
            thread_refs: list[str] = []
            if payload.headers.in_reply_to:
                thread_refs.append(payload.headers.in_reply_to.strip())
            if payload.headers.references:
                thread_refs.extend(
                    r.strip() for r in payload.headers.references.split() if r.strip()
                )
            if thread_refs:
                for ref_id in thread_refs:
                    result = await self._session.execute(
                        text(
                            "SELECT parent_kind, parent_id FROM activities"
                            " WHERE workspace_id = :ws AND kind = 'email'"
                            " AND deleted_at IS NULL"
                            " AND payload->>'message_id' = :mid"
                            " LIMIT 1"
                        ),
                        {"ws": str(workspace_id), "mid": ref_id},
                    )
                    row = result.fetchone()
                    if row and row[1] is not None:
                        parent_kind = str(row[0])
                        parent_id = uuid.UUID(str(row[1]))
                        break

        # ------------------------------------------------------------------
        # Collect header metadata for payload storage
        # ------------------------------------------------------------------
        message_id: str | None = None
        thread_refs_stored: list[str] = []
        if payload.headers:
            message_id = payload.headers.message_id
            if payload.headers.in_reply_to:
                thread_refs_stored.append(payload.headers.in_reply_to.strip())
            if payload.headers.references:
                thread_refs_stored.extend(
                    r.strip() for r in payload.headers.references.split() if r.strip()
                )

        email_payload: dict[str, Any] = {
            "from": from_addr,
            "message_id": message_id,
            "thread_refs": thread_refs_stored,
            "spf": spf or None,
            "dkim": dkim or None,
        }

        activity = await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            actor_user_id=None,
            parent_kind=parent_kind,
            parent_id=parent_id,
            kind="email",
            direction="inbound",
            subject=payload.subject,
            body=body_text or None,
            payload=email_payload,
            occurred_at=datetime.datetime.now(datetime.UTC),
        )

        # Bump last_activity_at when parent is resolved
        if parent_id is not None:
            await self._update_last_activity(parent_kind, parent_id, workspace_id)

        # ------------------------------------------------------------------
        # T18 — Attachments via EPIC-10 AttachmentService flow
        # Each inbound attachment: decode base64 → upload → attach to activity.
        # A too-large attachment is logged and skipped (T19 friendly bounce) —
        # we do NOT abort the whole message for one oversize file.
        # ------------------------------------------------------------------
        if payload.attachments:
            att_svc = AttachmentService(self._session)
            attachment_ids: list[uuid.UUID] = []

            for att in payload.attachments:
                if not att.content:
                    # URL-only attachment (not yet supported); skip.
                    logger.info(
                        "Inbound attachment has no inline content; skipped",
                        extra={
                            "attachment_filename": att.filename,
                            "workspace_id": str(workspace_id),
                        },
                    )
                    continue
                try:
                    file_bytes = base64.b64decode(att.content)
                except Exception as decode_err:
                    logger.warning(
                        "Inbound attachment base64 decode failed; skipped: %s",
                        decode_err,
                        extra={
                            "attachment_filename": att.filename,
                            "workspace_id": str(workspace_id),
                        },
                    )
                    continue

                try:
                    uploaded = await att_svc.upload(
                        fileobj=file_bytes,
                        filename=att.filename,
                        mime_type=att.content_type,
                        size_bytes=len(file_bytes),
                        organization_id=organization_id,
                        workspace_id=workspace_id,
                        uploaded_by=None,
                    )
                    attachment_ids.append(uploaded.id)
                except AppError as app_err:
                    if app_err.code == "E_FILE_TOO_LARGE":
                        # T19 — friendly bounce: log and skip, don't 500.
                        logger.warning(
                            "Inbound attachment rejected (too large): %s",
                            att.filename,
                            extra={
                                "workspace_id": str(workspace_id),
                                "attachment_filename": att.filename,
                                "size_bytes": len(file_bytes),
                                "limit_bytes": get_settings().attachment_max_bytes,
                            },
                        )
                    else:
                        logger.warning(
                            "Inbound attachment upload failed (%s): %s",
                            app_err.code,
                            att.filename,
                            extra={"workspace_id": str(workspace_id)},
                        )
                    continue

            if attachment_ids:
                await att_svc.attach(
                    AttachIn(
                        parent_kind="activity",
                        parent_id=activity.id,
                        attachment_ids=attachment_ids,
                    ),
                    workspace_id=workspace_id,
                )

        return {"status": "ok", "id": str(activity.id), "parent_kind": parent_kind}

    # ------------------------------------------------------------------
    # Trash lifecycle (EPIC-16 / STORY-061)
    # ------------------------------------------------------------------

    async def list_trash(
        self,
        workspace_id: uuid.UUID,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Activity], int]:
        """Return (items, total) of soft-deleted activities for this workspace.

        Each item has enough fields to build a TrashItem:
        kind="activity", id, label (subject or kind), deleted_at, workspace_id.
        """
        return await self._repo.list_soft_deleted(
            workspace_id=workspace_id, limit=limit, offset=offset
        )

    async def restore(
        self,
        activity_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> Activity:
        """Restore (un-delete) a soft-deleted activity.

        Activity is a leaf — no children to cascade-restore.
        Records an audit row in the same transaction.
        """
        activity = await self._repo.get_soft_deleted(activity_id, workspace_id=workspace_id)
        if activity is None:
            from app.core.exceptions import AppError
            raise AppError("E_NOT_FOUND", "Soft-deleted activity not found", status_code=404)

        activity = await self._repo.restore_row(activity)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="activity.restored",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="activity",
            resource_id=str(activity_id),
        )
        return activity

    async def purge(
        self,
        activity_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Mark a trashed activity as purged (sets purged_at). Does NOT delete from DB."""
        activity = await self._repo.get_soft_deleted(activity_id, workspace_id=workspace_id)
        if activity is None:
            from app.core.exceptions import AppError
            raise AppError("E_NOT_FOUND", "Soft-deleted activity not found", status_code=404)
        await self._repo.purge_row(activity)
        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="activity.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="activity",
            resource_id=str(activity_id),
        )

    async def hard_delete(
        self,
        activity_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Permanently delete a soft-deleted activity.

        Activity is a leaf — no children to cascade-delete.
        Attachment links are left for the orphan-purge worker.
        Records an audit row in the same transaction.
        """
        activity = await self._repo.get_soft_deleted(activity_id, workspace_id=workspace_id)
        if activity is None:
            from app.core.exceptions import AppError
            raise AppError("E_NOT_FOUND", "Soft-deleted activity not found", status_code=404)

        await self._repo.hard_delete_row(activity)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="activity.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="activity",
            resource_id=str(activity_id),
        )

    async def restore_cascade_for_parent(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
    ) -> None:
        """Restore all soft-deleted activities whose parent is (parent_kind, parent_id).

        Called by parent services (lead/account/deal/task) during their cascade-restore.
        No audit rows are written here — the parent service's restore() already audits
        the parent action; individual activity restores at cascade level are low-signal.
        """
        activities = await self._repo.list_soft_deleted_for_parent(
            workspace_id=workspace_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
        )
        for activity in activities:
            await self._repo.restore_row(activity)

    async def hard_delete_cascade_for_parent(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
    ) -> None:
        """Hard-delete all soft-deleted activities whose parent is (parent_kind, parent_id).

        Called by parent services during their cascade hard-delete.
        attachment_links rows for these activities become orphans handled by
        the existing orphan-purge worker — no cross-module SQL is issued here.
        """
        activities = await self._repo.list_soft_deleted_for_parent(
            workspace_id=workspace_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
        )
        for activity in activities:
            await self._repo.hard_delete_row(activity)

    async def _update_last_activity(
        self,
        parent_kind: str,
        parent_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> None:
        """Bump last_activity_at on the parent record, workspace-scoped.

        No-ops for parent kinds whose table does not carry last_activity_at
        (e.g. "task"). The WHERE clause includes workspace_id and deleted_at IS NULL
        to satisfy ADR-0005 rule 29 (service-layer must agree with RLS).
        """
        table = _LAST_ACTIVITY_TABLE.get(parent_kind)
        if table:
            await self._session.execute(
                text(
                    f"UPDATE {table} SET last_activity_at = now()"
                    " WHERE id = :id AND workspace_id = :ws AND deleted_at IS NULL"
                ),
                {"id": str(parent_id), "ws": str(workspace_id)},
            )

    # ------------------------------------------------------------------
    # EPIC-21 / STORY-074 T4 — Report builder aggregation
    # ------------------------------------------------------------------

    async def aggregate(
        self,
        spec: AggregationSpec,
        *,
        ws_tz: str = "UTC",
    ) -> tuple[list[AggRow], AggTotals]:
        """Delegate to ActivityRepository.aggregate().

        ``ws_tz`` is an IANA timezone string the caller resolves from
        WorkspaceService.get_workspace_timezone_currency() before calling here.
        """
        return await self._repo.aggregate(spec, ws_tz=ws_tz)
