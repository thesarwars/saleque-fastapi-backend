"""Unit tests for the Activity module — service layer (STORY-036).

All repos, sessions, and the membership service are mocked so no DB
connection is needed. Focus areas:

- T1: parent existence check → 422 for bogus parent_id, skip for "unmatched"
- T2: _update_last_activity called correctly (unmatched is a no-op)
- T3: @mention extraction → payload.mentions populated; invalid tokens dropped
- T4: bleach sanitization strips XSS (<script>, onerror=, javascript:)
- Soft-delete behavior
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.exceptions import AppError
from app.modules.activity.schemas import ActivityCreateIn
from app.modules.activity.service import ActivityService, _sanitize
from app.modules.organization.schemas import MemberListOut, MemberOut

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    return session


def _ids(n: int = 1) -> list[uuid.UUID]:
    return [uuid.uuid7() for _ in range(n)]


def _make_activity(**over) -> SimpleNamespace:
    now = datetime.datetime.now(datetime.UTC)
    base = dict(
        id=uuid.uuid7(),
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        actor_user_id=uuid.uuid7(),
        parent_kind="lead",
        parent_id=uuid.uuid7(),
        kind="note",
        direction=None,
        subject=None,
        body="hello",
        payload=None,
        occurred_at=now,
        created_at=now,
        updated_at=now,
        deleted_at=None,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _member(email: str) -> MemberOut:
    return MemberOut(
        membership_id=uuid.uuid7(),
        user_id=uuid.uuid7(),
        email=email,
        full_name="Test User",
        role_id=uuid.uuid7(),
        role_name="member",
        status="active",
        joined_at=datetime.datetime.now(datetime.UTC),
    )


def _wire(svc: ActivityService) -> None:
    """Replace the repo with an AsyncMock double."""
    svc._repo = AsyncMock()


def _wire_parent_found(svc: ActivityService) -> None:
    """Make session.execute return a row so parent check passes."""
    row = MagicMock()
    result = MagicMock()
    result.fetchone = MagicMock(return_value=row)
    svc._session.execute = AsyncMock(return_value=result)


def _wire_parent_not_found(svc: ActivityService) -> None:
    """Make session.execute return None so parent check raises 422."""
    result = MagicMock()
    result.fetchone = MagicMock(return_value=None)
    svc._session.execute = AsyncMock(return_value=result)


def _wire_no_members(svc: ActivityService) -> None:
    """Make membership service return empty member list."""
    svc._membership_svc = AsyncMock()
    svc._membership_svc.list_members = AsyncMock(
        return_value=MemberListOut(members=[], invites=[])
    )


def _wire_members(svc: ActivityService, *emails: str) -> list[MemberOut]:
    """Make membership service return members with the given emails."""
    members = [_member(e) for e in emails]
    svc._membership_svc = AsyncMock()
    svc._membership_svc.list_members = AsyncMock(
        return_value=MemberListOut(members=members, invites=[])
    )
    return members


# ---------------------------------------------------------------------------
# T4: _sanitize helper — XSS stripping
# ---------------------------------------------------------------------------


class TestSanitize:
    def test_strips_script_tags(self) -> None:
        dirty = "<script>alert('xss')</script><b>bold</b>"
        clean = _sanitize(dirty)
        # The <script> tag itself must be stripped; bleach preserves text content
        # of stripped tags (strip=True mode) so the tag wrapper is gone.
        assert "<script>" not in (clean or "")
        assert "</script>" not in (clean or "")
        assert "<b>bold</b>" in (clean or "")

    def test_strips_onerror_attribute(self) -> None:
        dirty = '<img src="x" onerror="alert(1)">'
        clean = _sanitize(dirty)
        assert "onerror" not in (clean or "")

    def test_strips_javascript_href(self) -> None:
        dirty = '<a href="javascript:alert(1)">click</a>'
        clean = _sanitize(dirty)
        # href with javascript: must be stripped; link text preserved
        assert "javascript:" not in (clean or "")

    def test_strips_onclick_attribute(self) -> None:
        dirty = '<p onclick="evil()">text</p>'
        clean = _sanitize(dirty)
        assert "onclick" not in (clean or "")

    def test_preserves_https_link(self) -> None:
        html = '<a href="https://example.com" rel="noopener">safe</a>'
        clean = _sanitize(html)
        assert "https://example.com" in (clean or "")

    def test_preserves_mailto_link(self) -> None:
        html = '<a href="mailto:user@example.com">email</a>'
        clean = _sanitize(html)
        assert "mailto:" in (clean or "")

    def test_preserves_bold_italic_list(self) -> None:
        html = "<b>Bold</b> <i>Italic</i> <ul><li>item</li></ul>"
        clean = _sanitize(html)
        assert "<b>Bold</b>" in (clean or "")
        assert "<i>Italic</i>" in (clean or "")
        assert "<li>item</li>" in (clean or "")

    def test_none_input_returns_none(self) -> None:
        assert _sanitize(None) is None

    def test_empty_string_returns_empty(self) -> None:
        assert _sanitize("") == ""


# ---------------------------------------------------------------------------
# T1: parent existence check in create_activity
# ---------------------------------------------------------------------------


class TestCreateActivityParentCheck:
    @pytest.mark.asyncio
    async def test_bogus_lead_id_raises_422(self, mock_session) -> None:
        ws_id, org_id, user_id, bogus_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_not_found(svc)
        _wire_no_members(svc)

        with pytest.raises(AppError) as ei:
            await svc.create_activity(
                ActivityCreateIn(
                    parent_kind="lead",
                    parent_id=bogus_id,
                    kind="note",
                    body="Hello",
                ),
                workspace_id=ws_id,
                organization_id=org_id,
                actor_user_id=user_id,
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT"

    @pytest.mark.asyncio
    async def test_bogus_deal_id_raises_422(self, mock_session) -> None:
        ws_id, org_id, user_id, bogus_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_not_found(svc)
        _wire_no_members(svc)

        with pytest.raises(AppError) as ei:
            await svc.create_activity(
                ActivityCreateIn(
                    parent_kind="deal",
                    parent_id=bogus_id,
                    kind="call",
                ),
                workspace_id=ws_id,
                organization_id=org_id,
                actor_user_id=user_id,
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT"

    @pytest.mark.asyncio
    async def test_bogus_account_id_raises_422(self, mock_session) -> None:
        ws_id, org_id, user_id, bogus_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_not_found(svc)
        _wire_no_members(svc)

        with pytest.raises(AppError) as ei:
            await svc.create_activity(
                ActivityCreateIn(
                    parent_kind="account",
                    parent_id=bogus_id,
                    kind="meeting",
                ),
                workspace_id=ws_id,
                organization_id=org_id,
                actor_user_id=user_id,
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT"

    @pytest.mark.asyncio
    async def test_bogus_task_id_raises_422(self, mock_session) -> None:
        ws_id, org_id, user_id, bogus_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_not_found(svc)
        _wire_no_members(svc)

        with pytest.raises(AppError) as ei:
            await svc.create_activity(
                ActivityCreateIn(
                    parent_kind="task",
                    parent_id=bogus_id,
                    kind="note",
                ),
                workspace_id=ws_id,
                organization_id=org_id,
                actor_user_id=user_id,
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT"

    @pytest.mark.asyncio
    async def test_valid_parent_allows_create(self, mock_session) -> None:
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        _wire_no_members(svc)
        created = _make_activity(workspace_id=ws_id, parent_kind="lead", parent_id=parent_id)
        svc._repo.create = AsyncMock(return_value=created)

        result, new_notif_ids = await svc.create_activity(
            ActivityCreateIn(
                parent_kind="lead",
                parent_id=parent_id,
                kind="note",
                body="Hello",
            ),
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
        )
        assert result is created
        assert new_notif_ids == []
        svc._repo.create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unmatched_parent_kind_skips_check(self, mock_session) -> None:
        """parent_kind='unmatched' must never trigger a DB existence check."""
        ws_id, org_id, user_id = _ids(3)
        svc = ActivityService(mock_session)
        _wire(svc)
        # session.execute should NOT be called for the parent check
        svc._session.execute = AsyncMock(side_effect=AssertionError("should not be called"))
        _wire_no_members(svc)
        created = _make_activity(workspace_id=ws_id, parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=created)

        result, new_notif_ids = await svc.create_activity(
            ActivityCreateIn(
                parent_kind="unmatched",
                parent_id=None,
                kind="email",
            ),
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
        )
        assert result is created
        assert new_notif_ids == []


# ---------------------------------------------------------------------------
# T1: parent existence check in create_note
# ---------------------------------------------------------------------------


class TestCreateNoteParentCheck:
    @pytest.mark.asyncio
    async def test_bogus_parent_raises_422(self, mock_session) -> None:
        ws_id, org_id, user_id, bogus_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_not_found(svc)
        _wire_no_members(svc)

        with pytest.raises(AppError) as ei:
            await svc.create_note(
                workspace_id=ws_id,
                organization_id=org_id,
                actor_user_id=user_id,
                parent_kind="deal",
                parent_id=bogus_id,
                body="A note",
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT"

    @pytest.mark.asyncio
    async def test_valid_parent_allows_note_create(self, mock_session) -> None:
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        _wire_no_members(svc)
        created = _make_activity(
            workspace_id=ws_id, parent_kind="deal", parent_id=parent_id, kind="note"
        )
        svc._repo.create = AsyncMock(return_value=created)

        result, new_notif_ids = await svc.create_note(
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
            parent_kind="deal",
            parent_id=parent_id,
            body="Hello deal!",
        )
        assert result is created
        assert new_notif_ids == []
        svc._repo.create.assert_awaited_once()


# ---------------------------------------------------------------------------
# T2: last_activity_at update and unmatched no-op
# ---------------------------------------------------------------------------


class TestLastActivityUpdate:
    @pytest.mark.asyncio
    async def test_create_activity_calls_update_last_activity(self, mock_session) -> None:
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        _wire_no_members(svc)
        created = _make_activity(
            workspace_id=ws_id, parent_kind="lead", parent_id=parent_id
        )
        svc._repo.create = AsyncMock(return_value=created)
        # Track _update_last_activity calls (now receives 3 args: kind, pid, ws_id)
        update_calls: list[tuple] = []

        async def spy(kind, pid, ws):
            update_calls.append((kind, pid, ws))

        svc._update_last_activity = spy

        await svc.create_activity(
            ActivityCreateIn(
                parent_kind="lead",
                parent_id=parent_id,
                kind="note",
            ),
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
        )
        assert update_calls == [("lead", parent_id, ws_id)]

    @pytest.mark.asyncio
    async def test_unmatched_does_not_call_update_last_activity(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_no_members(svc)
        created = _make_activity(
            workspace_id=ws_id, parent_kind="unmatched", parent_id=None
        )
        svc._repo.create = AsyncMock(return_value=created)
        update_calls: list = []

        async def spy(kind, pid, ws):
            update_calls.append((kind, pid, ws))

        svc._update_last_activity = spy

        # No parent_id → _update_last_activity must NOT be called
        await svc.create_activity(
            ActivityCreateIn(
                parent_kind="unmatched",
                parent_id=None,
                kind="email",
            ),
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
        )
        assert update_calls == []

    @pytest.mark.asyncio
    async def test_task_parent_no_ops_last_activity_update(self, mock_session) -> None:
        """_update_last_activity must silently no-op for parent_kind='task'.

        The tasks table has no last_activity_at column, so the UPDATE must never
        be issued — if it were, PostgreSQL would raise UndefinedColumn at commit.
        We drive the real _update_last_activity (no spy/mock substitution) and
        assert that session.execute is NOT called with an UPDATE statement.
        """
        ws_id, parent_id = _ids(2)
        svc = ActivityService(mock_session)
        # Do NOT replace _update_last_activity — call the real implementation
        execute_calls: list = []

        async def tracking_execute(stmt, params=None):
            execute_calls.append(str(stmt))
            result = MagicMock()
            result.fetchone = MagicMock(return_value=None)
            return result

        mock_session.execute = AsyncMock(side_effect=tracking_execute)

        await svc._update_last_activity("task", parent_id, ws_id)

        # No UPDATE should have been executed (tasks has no last_activity_at)
        update_stmts = [s for s in execute_calls if "UPDATE" in s.upper()]
        assert update_stmts == [], (
            f"Expected no UPDATE for task parent, but got: {update_stmts}"
        )

    @pytest.mark.asyncio
    async def test_lead_parent_update_includes_workspace_predicate(
        self, mock_session
    ) -> None:
        """_update_last_activity UPDATE for leads must include workspace_id predicate.

        ADR-0005 rule 29: service-layer must agree with RLS. The UPDATE WHERE
        clause must carry both id= and workspace_id= so a same-id-collision record
        in a different workspace is never bumped.
        """
        ws_id, parent_id = _ids(2)
        svc = ActivityService(mock_session)
        execute_calls: list[tuple] = []

        async def tracking_execute(stmt, params=None):
            execute_calls.append((str(stmt), params or {}))
            return MagicMock()

        mock_session.execute = AsyncMock(side_effect=tracking_execute)

        await svc._update_last_activity("lead", parent_id, ws_id)

        assert execute_calls, "Expected at least one execute call for lead parent"
        sql_text, bound_params = execute_calls[0]
        assert "workspace_id" in sql_text.lower(), (
            "UPDATE must include workspace_id predicate"
        )
        assert str(ws_id) == bound_params.get("ws"), (
            "workspace_id bound param must match the provided workspace"
        )
        assert str(parent_id) == bound_params.get("id"), (
            "id bound param must match parent_id"
        )
        assert "deleted_at" in sql_text.lower(), (
            "UPDATE must guard against deleted records"
        )


# ---------------------------------------------------------------------------
# T3: @mention resolution in create_activity (note kind)
# ---------------------------------------------------------------------------


class TestMentionResolution:
    @pytest.mark.asyncio
    async def test_valid_mention_stored_in_payload(self, mock_session) -> None:
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        members = _wire_members(svc, "alice@example.com", "bob@example.com")

        created = _make_activity(workspace_id=ws_id)
        svc._repo.create = AsyncMock(return_value=created)

        await svc.create_activity(
            ActivityCreateIn(
                parent_kind="lead",
                parent_id=parent_id,
                kind="note",
                body="Hey @alice can you check this?",
            ),
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        payload = call_kwargs.get("payload") or {}
        assert "mentions" in payload
        alice_id = str(members[0].user_id)
        assert alice_id in payload["mentions"]
        bob_id = str(members[1].user_id)
        assert bob_id not in payload["mentions"]

    @pytest.mark.asyncio
    async def test_invalid_mention_token_silently_dropped(self, mock_session) -> None:
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        _wire_members(svc, "alice@example.com")

        created = _make_activity(workspace_id=ws_id)
        svc._repo.create = AsyncMock(return_value=created)

        await svc.create_activity(
            ActivityCreateIn(
                parent_kind="lead",
                parent_id=parent_id,
                kind="note",
                body="Hey @nobody please respond",
            ),
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        payload = call_kwargs.get("payload") or {}
        assert payload.get("mentions") == []

    @pytest.mark.asyncio
    async def test_multiple_mentions_both_stored(self, mock_session) -> None:
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        members = _wire_members(svc, "alice@example.com", "bob@example.com")

        created = _make_activity(workspace_id=ws_id)
        svc._repo.create = AsyncMock(return_value=created)

        await svc.create_activity(
            ActivityCreateIn(
                parent_kind="lead",
                parent_id=parent_id,
                kind="note",
                body="Hey @alice and @bob, review this.",
            ),
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        payload = call_kwargs.get("payload") or {}
        alice_id = str(members[0].user_id)
        bob_id = str(members[1].user_id)
        assert alice_id in payload["mentions"]
        assert bob_id in payload["mentions"]

    @pytest.mark.asyncio
    async def test_mention_resolution_case_insensitive(self, mock_session) -> None:
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        members = _wire_members(svc, "Alice@example.com")

        created = _make_activity(workspace_id=ws_id)
        svc._repo.create = AsyncMock(return_value=created)

        await svc.create_activity(
            ActivityCreateIn(
                parent_kind="lead",
                parent_id=parent_id,
                kind="note",
                body="Hey @alice great work",
            ),
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        payload = call_kwargs.get("payload") or {}
        assert str(members[0].user_id) in payload.get("mentions", [])

    @pytest.mark.asyncio
    async def test_non_note_kind_does_not_set_mentions(self, mock_session) -> None:
        """Mention resolution only runs for kind=note; other kinds should not touch payload."""
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        _wire_members(svc, "alice@example.com")

        created = _make_activity(workspace_id=ws_id)
        svc._repo.create = AsyncMock(return_value=created)

        await svc.create_activity(
            ActivityCreateIn(
                parent_kind="lead",
                parent_id=parent_id,
                kind="call",
                body="Called @alice",
            ),
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        payload = call_kwargs.get("payload")
        # "mentions" key must not be present for non-note activities
        if payload is not None:
            assert "mentions" not in payload

    @pytest.mark.asyncio
    async def test_create_note_mentions_stored_in_payload(self, mock_session) -> None:
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        members = _wire_members(svc, "carol@example.com")

        created = _make_activity(workspace_id=ws_id)
        svc._repo.create = AsyncMock(return_value=created)

        await svc.create_note(
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
            parent_kind="deal",
            parent_id=parent_id,
            body="Please review @carol",
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        payload = call_kwargs.get("payload") or {}
        assert str(members[0].user_id) in payload.get("mentions", [])

    @pytest.mark.asyncio
    async def test_create_note_no_mentions_stores_empty_list(self, mock_session) -> None:
        """create_note must always persist {"mentions": []} (not None) when there are
        no valid mentions, to keep payload shape consistent with create_activity."""
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        _wire_no_members(svc)

        created = _make_activity(workspace_id=ws_id)
        svc._repo.create = AsyncMock(return_value=created)

        await svc.create_note(
            workspace_id=ws_id,
            organization_id=org_id,
            actor_user_id=user_id,
            parent_kind="deal",
            parent_id=parent_id,
            body="No at-signs here",
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        payload = call_kwargs.get("payload")
        # Must be {"mentions": []} — not None
        assert payload is not None, "payload must not be None for note-kind"
        assert payload.get("mentions") == [], (
            "payload['mentions'] must be [] when there are no resolved mentions"
        )


# ---------------------------------------------------------------------------
# EPIC-11: mention_in_note notification wiring
#
# NotificationService is imported lazily inside the module-level
# _notify_mention_in_note helper (mirroring task.assigned's
# _notify_task_assigned in app/modules/task/service.py), so it is patched at
# its source module — see
# tests/api/notifications/test_notifications_api.py::TestTaskAssignmentNotification
# for the equivalent task.assigned tests this mirrors.
# ---------------------------------------------------------------------------


class TestMentionInNoteNotification:
    @pytest.mark.asyncio
    async def test_create_activity_notifies_each_mentioned_user_except_actor(
        self, mock_session
    ) -> None:
        ws_id, org_id, actor_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        alice = _member("alice@example.com")
        # The actor also @mentions themselves — must be excluded from recipients.
        self_member = MemberOut(
            membership_id=uuid.uuid7(),
            user_id=actor_id,
            email="me@example.com",
            full_name="Actor",
            role_id=uuid.uuid7(),
            role_name="member",
            status="active",
            joined_at=datetime.datetime.now(datetime.UTC),
        )
        svc._membership_svc = AsyncMock()
        svc._membership_svc.list_members = AsyncMock(
            return_value=MemberListOut(members=[alice, self_member], invites=[])
        )

        created = _make_activity(workspace_id=ws_id, parent_kind="lead", parent_id=parent_id)
        svc._repo.create = AsyncMock(return_value=created)

        new_id = uuid.uuid7()
        with patch(
            "app.modules.notification.service.NotificationService"
        ) as MockNotifSvc:
            inst = AsyncMock()
            inst.create = AsyncMock(return_value=[new_id])
            MockNotifSvc.return_value = inst

            activity, new_notif_ids = await svc.create_activity(
                ActivityCreateIn(
                    parent_kind="lead",
                    parent_id=parent_id,
                    kind="note",
                    body="Hey @alice and @me, please review",
                ),
                workspace_id=ws_id,
                organization_id=org_id,
                actor_user_id=actor_id,
            )

        assert activity is created
        assert new_notif_ids == [new_id]
        inst.create.assert_awaited_once()
        call_kwargs = inst.create.await_args.kwargs
        assert call_kwargs["event_kind"] == "mention_in_note"
        assert call_kwargs["recipients"] == [alice.user_id]
        assert call_kwargs["workspace_id"] == ws_id
        assert str(created.id) in call_kwargs["dedup_key"]

    @pytest.mark.asyncio
    async def test_create_activity_self_mention_only_creates_no_notif(
        self, mock_session
    ) -> None:
        """When the only @mention resolves to the actor, no notification fires."""
        ws_id, org_id, actor_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        self_member = MemberOut(
            membership_id=uuid.uuid7(),
            user_id=actor_id,
            email="me@example.com",
            full_name="Actor",
            role_id=uuid.uuid7(),
            role_name="member",
            status="active",
            joined_at=datetime.datetime.now(datetime.UTC),
        )
        svc._membership_svc = AsyncMock()
        svc._membership_svc.list_members = AsyncMock(
            return_value=MemberListOut(members=[self_member], invites=[])
        )

        created = _make_activity(workspace_id=ws_id, parent_kind="lead", parent_id=parent_id)
        svc._repo.create = AsyncMock(return_value=created)

        with patch(
            "app.modules.notification.service.NotificationService"
        ) as MockNotifSvc:
            _, new_notif_ids = await svc.create_activity(
                ActivityCreateIn(
                    parent_kind="lead",
                    parent_id=parent_id,
                    kind="note",
                    body="Note to self @me",
                ),
                workspace_id=ws_id,
                organization_id=org_id,
                actor_user_id=actor_id,
            )
            MockNotifSvc.assert_not_called()

        assert new_notif_ids == []

    @pytest.mark.asyncio
    async def test_create_note_notifies_mentioned_user(self, mock_session) -> None:
        """create_note wires the same notification producer as create_activity."""
        ws_id, org_id, actor_id, parent_id = _ids(4)
        svc = ActivityService(mock_session)
        _wire(svc)
        _wire_parent_found(svc)
        members = _wire_members(svc, "carol@example.com")

        created = _make_activity(workspace_id=ws_id, parent_kind="deal", parent_id=parent_id)
        svc._repo.create = AsyncMock(return_value=created)

        new_id = uuid.uuid7()
        with patch(
            "app.modules.notification.service.NotificationService"
        ) as MockNotifSvc:
            inst = AsyncMock()
            inst.create = AsyncMock(return_value=[new_id])
            MockNotifSvc.return_value = inst

            _, new_notif_ids = await svc.create_note(
                workspace_id=ws_id,
                organization_id=org_id,
                actor_user_id=actor_id,
                parent_kind="deal",
                parent_id=parent_id,
                body="Please review @carol",
            )

        assert new_notif_ids == [new_id]
        inst.create.assert_awaited_once()
        call_kwargs = inst.create.await_args.kwargs
        assert call_kwargs["event_kind"] == "mention_in_note"
        assert call_kwargs["recipients"] == [members[0].user_id]


# ---------------------------------------------------------------------------
# Soft-delete behavior
# ---------------------------------------------------------------------------


class TestSoftDelete:
    @pytest.mark.asyncio
    async def test_delete_activity_marks_deleted_at(self, mock_session) -> None:
        ws_id = uuid.uuid7()
        svc = ActivityService(mock_session)
        _wire(svc)
        activity = _make_activity(workspace_id=ws_id)
        svc._repo.get = AsyncMock(return_value=activity)
        svc._repo.soft_delete = AsyncMock()

        await svc.delete_activity(activity.id, workspace_id=ws_id)
        svc._repo.soft_delete.assert_awaited_once_with(activity)

    @pytest.mark.asyncio
    async def test_delete_missing_activity_raises_404(self, mock_session) -> None:
        ws_id = uuid.uuid7()
        svc = ActivityService(mock_session)
        _wire(svc)
        svc._repo.get = AsyncMock(return_value=None)

        with pytest.raises(AppError) as ei:
            await svc.delete_activity(uuid.uuid7(), workspace_id=ws_id)
        assert ei.value.status_code == 404
        assert ei.value.code == "E_NOT_FOUND"


# ---------------------------------------------------------------------------
# recent() — newest-first ordering and limit enforcement (STORY-054 / T5)
# ---------------------------------------------------------------------------


class TestRecent:
    """Tests for ActivityService.recent() — analytics feed helper."""

    def _make_activities_ordered(
        self, ws_id: uuid.UUID, n: int
    ) -> list[SimpleNamespace]:
        """Return n activities with strictly decreasing occurred_at timestamps."""
        base = datetime.datetime(2026, 1, 10, 12, 0, 0, tzinfo=datetime.UTC)
        activities = []
        for i in range(n):
            activities.append(
                _make_activity(
                    id=uuid.uuid7(),
                    workspace_id=ws_id,
                    occurred_at=base - datetime.timedelta(minutes=i),
                )
            )
        return activities

    @pytest.mark.asyncio
    async def test_recent_returns_newest_first(self, mock_session) -> None:
        """recent() must return activities ordered newest-first."""
        ws_id = uuid.uuid7()
        svc = ActivityService(mock_session)
        _wire(svc)

        # Repo returns rows already ordered newest-first (as the repo query does)
        rows = self._make_activities_ordered(ws_id, 3)
        svc._repo.recent = AsyncMock(return_value=rows)

        # Patch _serialize_with_actors to pass through as ActivityOut-like objects
        async def _passthrough(activities):
            from app.modules.activity.schemas import ActivityOut

            return [ActivityOut.model_validate(a.__dict__) for a in activities]

        svc._serialize_with_actors = _passthrough

        result = await svc.recent(workspace_id=ws_id, limit=3)

        svc._repo.recent.assert_awaited_once_with(workspace_id=ws_id, limit=3)
        assert len(result) == 3
        # Verify newest-first: each item occurred_at >= next item occurred_at
        for i in range(len(result) - 1):
            assert result[i].occurred_at >= result[i + 1].occurred_at

    @pytest.mark.asyncio
    async def test_recent_respects_limit(self, mock_session) -> None:
        """recent() must pass the limit parameter down to the repository."""
        ws_id = uuid.uuid7()
        svc = ActivityService(mock_session)
        _wire(svc)

        rows = self._make_activities_ordered(ws_id, 5)
        svc._repo.recent = AsyncMock(return_value=rows[:5])

        async def _passthrough(activities):
            from app.modules.activity.schemas import ActivityOut

            return [ActivityOut.model_validate(a.__dict__) for a in activities]

        svc._serialize_with_actors = _passthrough

        await svc.recent(workspace_id=ws_id, limit=5)
        svc._repo.recent.assert_awaited_once_with(workspace_id=ws_id, limit=5)

    @pytest.mark.asyncio
    async def test_recent_default_limit_is_10(self, mock_session) -> None:
        """recent() default limit must be 10 when not supplied."""
        ws_id = uuid.uuid7()
        svc = ActivityService(mock_session)
        _wire(svc)

        svc._repo.recent = AsyncMock(return_value=[])

        async def _passthrough(activities):
            return []

        svc._serialize_with_actors = _passthrough

        await svc.recent(workspace_id=ws_id)
        svc._repo.recent.assert_awaited_once_with(workspace_id=ws_id, limit=10)

    @pytest.mark.asyncio
    async def test_recent_empty_workspace_returns_empty_list(self, mock_session) -> None:
        """recent() must return [] when no activities exist for the workspace."""
        ws_id = uuid.uuid7()
        svc = ActivityService(mock_session)
        _wire(svc)

        svc._repo.recent = AsyncMock(return_value=[])

        async def _passthrough(activities):
            return []

        svc._serialize_with_actors = _passthrough

        result = await svc.recent(workspace_id=ws_id, limit=10)
        assert result == []
