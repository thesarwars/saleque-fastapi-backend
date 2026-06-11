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

_ALLOWED_TAGS = ["b", "i", "u", "em", "strong", "a", "br", "ul", "ol", "li", "p"]
_ALLOWED_ATTRS = {"a": ["href", "title", "rel"]}

_PARENT_TABLE = {
    "lead": "leads",
    "account": "accounts",
    "deal": "deals",
    "task": "tasks",
}


def _sanitize(html: str | None) -> str | None:
    if not html:
        return html
    return bleach.clean(html, tags=_ALLOWED_TAGS, attributes=_ALLOWED_ATTRS, strip=True)


class ActivityService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = ActivityRepository(session)
        self._session = session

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
        clean_body = _sanitize(body)
        activity = await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            actor_user_id=actor_user_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            kind="note",
            body=clean_body,
            occurred_at=occurred_at or datetime.datetime.now(datetime.timezone.utc),
        )
        await self._update_last_activity(parent_kind, parent_id)
        return activity

    async def create_activity(
        self,
        payload: ActivityCreateIn,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID,
    ) -> Activity:
        body = _sanitize(payload.body)
        occurred_at = payload.occurred_at or datetime.datetime.now(datetime.timezone.utc)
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
            payload=payload.payload,
            occurred_at=occurred_at,
        )
        if payload.parent_id:
            await self._update_last_activity(payload.parent_kind, payload.parent_id)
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
            occurred_at=datetime.datetime.now(datetime.timezone.utc),
        )

    async def _update_last_activity(self, parent_kind: str, parent_id: uuid.UUID) -> None:
        table = _PARENT_TABLE.get(parent_kind)
        if table:
            await self._session.execute(
                text(f"UPDATE {table} SET last_activity_at = now() WHERE id = :id"),
                {"id": str(parent_id)},
            )
