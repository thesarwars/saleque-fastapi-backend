from __future__ import annotations

import datetime
import re
import uuid
from email import message_from_bytes
from email.policy import default as email_default_policy
from typing import Any

import bleach
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.activity.models import Activity
from app.modules.activity.repository import ActivityRepository
from app.modules.activity.schemas import ActivityCreateIn, ActivityListOut, ActivityOut
from app.modules.organization.membership_service import MembershipService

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

    async def list_for_record(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
        cursor: str | None = None,
        limit: int = 50,
    ) -> ActivityListOut:
        rows, next_cursor = await self._repo.list(
            workspace_id=workspace_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            cursor=cursor,
            limit=limit,
        )
        total = await self._repo.count(
            workspace_id=workspace_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
        )
        return ActivityListOut(
            items=[ActivityOut.model_validate(r) for r in rows],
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
    ) -> Activity:
        # T1: validate parent exists (workspace-scoped, non-FK polymorphic)
        await self._check_parent_exists(parent_kind, parent_id, workspace_id)

        clean_body = _sanitize(body)

        # T3: resolve @mention tokens against workspace members
        mentions = await self._resolve_mentions(clean_body, workspace_id, organization_id)
        # Always store mentions list (empty or not) so payload shape is consistent
        # with create_activity note path which always sets merged_payload["mentions"].
        note_payload: dict[str, Any] = {"mentions": mentions}

        # SEAM: mention notification delivery deferred to EPIC-11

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
        return activity

    async def create_activity(
        self,
        payload: ActivityCreateIn,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID,
    ) -> Activity:
        # T1: validate parent exists (workspace-scoped, non-FK polymorphic)
        await self._check_parent_exists(payload.parent_kind, payload.parent_id, workspace_id)

        body = _sanitize(payload.body)
        occurred_at = payload.occurred_at or datetime.datetime.now(datetime.UTC)

        # T3: merge @mention user_ids into payload.mentions for note-kind activities
        merged_payload: dict[str, Any] | None = dict(payload.payload) if payload.payload else {}
        if payload.kind == "note":
            mentions = await self._resolve_mentions(body, workspace_id, organization_id)
            merged_payload["mentions"] = mentions
        if not merged_payload:
            merged_payload = None

        # SEAM: mention notification delivery deferred to EPIC-11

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
        return activity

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
        raw_bytes: bytes,
    ) -> Activity:
        msg = message_from_bytes(raw_bytes, policy=email_default_policy)
        from_addr = str(msg.get("From", ""))
        subject = str(msg.get("Subject", ""))
        body_text: str = ""
        if msg.is_multipart():
            for part in msg.walk():
                ct = part.get_content_type()
                if ct == "text/plain":
                    body_text = part.get_content()
                    break
                if ct == "text/html" and not body_text:
                    body_text = _sanitize(part.get_content()) or ""
        else:
            body_text = msg.get_content() if msg.get_content_type() == "text/plain" else (
                _sanitize(msg.get_content()) or ""
            )

        parent_kind = "unmatched"
        parent_id: uuid.UUID | None = None

        if from_addr:
            email_match = re.search(r"<([^>]+)>", from_addr)
            clean_email = email_match.group(1) if email_match else from_addr.strip()
            result = await self._session.execute(
                text(
                    "SELECT id FROM leads WHERE workspace_id = :ws AND email = :email "
                    "AND deleted_at IS NULL LIMIT 1"
                ),
                {"ws": str(workspace_id), "email": clean_email.lower()},
            )
            row = result.fetchone()
            if row:
                parent_kind = "lead"
                parent_id = uuid.UUID(str(row[0]))

        return await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            actor_user_id=None,
            parent_kind=parent_kind,
            parent_id=parent_id,
            kind="email",
            direction="inbound",
            subject=subject,
            body=body_text,
            payload={"from": from_addr},
            occurred_at=datetime.datetime.now(datetime.UTC),
        )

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
