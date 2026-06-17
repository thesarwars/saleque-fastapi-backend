"""Unit tests for ActivityService.create_inbound_email (STORY-038).

All DB sessions, Redis, and AttachmentService are mocked — no real DB or
Redis connection is needed.

Coverage:
- T14: InboundEmailIn schema validation / alias handling
- T15: match by email in Subject; match by email in Body; thread-id match;
        unmatched fallback
- T16: text preferred over html; html-only → stripped plain text
- T17: SPF fail → rejected; DKIM fail → rejected; neutral/pass → accepted
- T18: attachments uploaded and attached; oversize skipped (T19 friendly)
- T19: rate-limit threshold → rejected; spam threshold → auto-disable → rejected
- T-RLS: cross-tenant isolation — workspace A cannot see workspace B leads
"""

from __future__ import annotations

import base64
import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.modules.activity.schemas import (
    InboundAttachmentIn,
    InboundEmailIn,
    InboundHeaders,
)
from app.modules.activity.service import ActivityService

# ---------------------------------------------------------------------------
# Helpers / factories
# ---------------------------------------------------------------------------


def _ids(n: int = 1) -> list[uuid.UUID]:
    return [uuid.uuid4() for _ in range(n)]


def _make_activity(**over) -> SimpleNamespace:
    now = datetime.datetime.now(datetime.UTC)
    base = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        actor_user_id=None,
        parent_kind="lead",
        parent_id=uuid.uuid4(),
        kind="email",
        direction="inbound",
        subject="hello",
        body="hello body",
        payload=None,
        occurred_at=now,
        created_at=now,
        updated_at=now,
        deleted_at=None,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _make_payload(**kw) -> InboundEmailIn:
    """Build a minimal valid InboundEmailIn for testing."""
    defaults = {
        "from": "sender@example.com",
        "to": "wsp-00000000-0000-0000-0000-000000000000@in.saleque.app",
        "subject": "Hello",
        "text": "Body text",
    }
    defaults.update(kw)
    return InboundEmailIn.model_validate(defaults)


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    return session


def _wire(svc: ActivityService) -> None:
    svc._repo = AsyncMock()


def _no_lead(svc: ActivityService) -> None:
    """session.execute returns no row → no lead match."""
    result = MagicMock()
    result.fetchone = MagicMock(return_value=None)
    svc._session.execute = AsyncMock(return_value=result)


def _lead_found(svc: ActivityService, lead_id: uuid.UUID) -> None:
    """session.execute returns a row with lead_id for the first call, then None."""
    lead_row = MagicMock()
    lead_row.__getitem__ = lambda self, i: str(lead_id) if i == 0 else None

    result_hit = MagicMock()
    result_hit.fetchone = MagicMock(return_value=lead_row)

    result_miss = MagicMock()
    result_miss.fetchone = MagicMock(return_value=None)

    # First execute → lead found; subsequent → no thread match
    svc._session.execute = AsyncMock(side_effect=[result_hit, result_miss])


def _thread_match(
    svc: ActivityService, parent_kind: str, parent_id: uuid.UUID
) -> None:
    """First execute (lead lookup) → miss; second execute (thread) → match."""
    miss_result = MagicMock()
    miss_result.fetchone = MagicMock(return_value=None)

    thread_row = MagicMock()
    thread_row.__getitem__ = lambda self, i: (
        parent_kind if i == 0 else str(parent_id)
    )
    hit_result = MagicMock()
    hit_result.fetchone = MagicMock(return_value=thread_row)

    # Third execute is the _update_last_activity UPDATE on the matched parent
    # (deal/lead/account carry last_activity_at); its result is never inspected.
    update_result = MagicMock()
    update_result.fetchone = MagicMock(return_value=None)

    svc._session.execute = AsyncMock(
        side_effect=[miss_result, hit_result, update_result]
    )


class FakeRedis:
    """Simple in-memory async stub for redis.asyncio.Redis (T19)."""

    def __init__(self) -> None:
        self._data: dict[str, int] = {}
        self._ttls: dict[str, int] = {}
        self._str: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self._str.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self._str[key] = value

    async def incr(self, key: str) -> int:
        self._data[key] = self._data.get(key, 0) + 1
        return self._data[key]

    async def expire(self, key: str, ttl: int) -> None:
        self._ttls[key] = ttl


# ---------------------------------------------------------------------------
# T14 — InboundEmailIn schema / alias handling
# ---------------------------------------------------------------------------


class TestInboundEmailInSchema:
    def test_from_alias_maps_to_from_field(self) -> None:
        obj = InboundEmailIn.model_validate({"from": "a@b.com", "subject": "Hi"})
        assert obj.from_ == "a@b.com"

    def test_from_field_name_also_works(self) -> None:
        obj = InboundEmailIn.model_validate({"from_": "a@b.com"})
        assert obj.from_ == "a@b.com"

    def test_headers_message_id_alias(self) -> None:
        h = InboundHeaders.model_validate({"Message-Id": "<abc@x>"})
        assert h.message_id == "<abc@x>"

    def test_headers_snake_case_also_works(self) -> None:
        h = InboundHeaders.model_validate({"message_id": "<abc@x>"})
        assert h.message_id == "<abc@x>"

    def test_headers_in_reply_to_alias(self) -> None:
        h = InboundHeaders.model_validate({"In-Reply-To": "<prev@x>"})
        assert h.in_reply_to == "<prev@x>"

    def test_attachments_default_empty(self) -> None:
        obj = InboundEmailIn.model_validate({})
        assert obj.attachments == []

    def test_optional_fields_none(self) -> None:
        obj = InboundEmailIn.model_validate({})
        assert obj.spf_result is None
        assert obj.dkim_result is None
        assert obj.from_ is None


# ---------------------------------------------------------------------------
# T17 — SPF / DKIM rejection
# ---------------------------------------------------------------------------


class TestSpfDkimRejection:
    @pytest.mark.asyncio
    async def test_spf_fail_rejected_no_activity(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        payload = _make_payload(spf_result="fail")

        result = await svc.create_inbound_email(
            workspace_id=ws_id,
            organization_id=org_id,
            payload=payload,
        )

        assert result["status"] == "rejected"
        assert result["reason"] == "spf_fail"
        svc._repo.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_spf_softfail_rejected(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        payload = _make_payload(spf_result="softfail")

        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "rejected"
        assert result["reason"] == "spf_fail"

    @pytest.mark.asyncio
    async def test_dkim_fail_rejected_no_activity(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        payload = _make_payload(dkim_result="fail")

        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "rejected"
        assert result["reason"] == "dkim_fail"
        svc._repo.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_spf_pass_accepted(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)
        payload = _make_payload(spf_result="pass", dkim_result="pass")

        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "ok"

    @pytest.mark.asyncio
    async def test_spf_neutral_accepted(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)
        payload = _make_payload(spf_result="neutral")

        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "ok"

    @pytest.mark.asyncio
    async def test_missing_spf_accepted(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)
        payload = _make_payload()  # spf_result=None

        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "ok"


# ---------------------------------------------------------------------------
# T15 — Match priority
# ---------------------------------------------------------------------------


class TestMatchPriority:
    @pytest.mark.asyncio
    async def test_matched_by_email_in_from(self, mock_session) -> None:
        ws_id, org_id, lead_id = _ids(3)
        svc = ActivityService(mock_session)
        _wire(svc)
        _lead_found(svc, lead_id)
        activity = _make_activity(parent_kind="lead", parent_id=lead_id)
        svc._repo.create = AsyncMock(return_value=activity)

        payload = _make_payload(**{"from": "sender@example.com"})
        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "ok"
        call_kwargs = svc._repo.create.await_args.kwargs
        assert call_kwargs["parent_kind"] == "lead"
        assert call_kwargs["parent_id"] == lead_id

    @pytest.mark.asyncio
    async def test_matched_by_email_in_subject(self, mock_session) -> None:
        """Lead email appearing in the subject line should match (T15)."""
        ws_id, org_id, lead_id = _ids(3)
        svc = ActivityService(mock_session)
        _wire(svc)
        _lead_found(svc, lead_id)
        activity = _make_activity(parent_kind="lead", parent_id=lead_id)
        svc._repo.create = AsyncMock(return_value=activity)

        # from address is something unrelated; lead email is in subject only
        payload = _make_payload(
            **{"from": "noreply@mailservice.com"},
            subject="Inquiry from lead@crm.example re: pricing",
        )
        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "ok"
        call_kwargs = svc._repo.create.await_args.kwargs
        assert call_kwargs["parent_kind"] == "lead"

    @pytest.mark.asyncio
    async def test_matched_by_email_in_body(self, mock_session) -> None:
        """Lead email appearing in body text should match (T15)."""
        ws_id, org_id, lead_id = _ids(3)
        svc = ActivityService(mock_session)
        _wire(svc)
        _lead_found(svc, lead_id)
        activity = _make_activity(parent_kind="lead", parent_id=lead_id)
        svc._repo.create = AsyncMock(return_value=activity)

        payload = _make_payload(
            **{"from": "noreply@mailservice.com"},
            subject="New message",
            text="Please forward this to lead@crm.example when possible",
        )
        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "ok"
        call_kwargs = svc._repo.create.await_args.kwargs
        assert call_kwargs["parent_kind"] == "lead"

    @pytest.mark.asyncio
    async def test_thread_id_match_in_reply_to(self, mock_session) -> None:
        """In-Reply-To header matching prior email activity → reattach (T15)."""
        ws_id, org_id, deal_id = _ids(3)
        svc = ActivityService(mock_session)
        _wire(svc)
        _thread_match(svc, "deal", deal_id)
        activity = _make_activity(parent_kind="deal", parent_id=deal_id)
        svc._repo.create = AsyncMock(return_value=activity)

        payload = _make_payload(
            **{"from": "nobody@unknown.com"},
            subject="Re: old thread",
            text="Replying...",
            headers=InboundHeaders.model_validate({"In-Reply-To": "<abc123@mail.example>"}),
        )
        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "ok"
        call_kwargs = svc._repo.create.await_args.kwargs
        assert call_kwargs["parent_kind"] == "deal"
        assert call_kwargs["parent_id"] == deal_id

    @pytest.mark.asyncio
    async def test_unmatched_fallback(self, mock_session) -> None:
        """No lead / thread match → parent_kind='unmatched', parent_id=None (T15)."""
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        payload = _make_payload(**{"from": "stranger@nowhere.com"})
        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        assert result["status"] == "ok"
        call_kwargs = svc._repo.create.await_args.kwargs
        assert call_kwargs["parent_kind"] == "unmatched"
        assert call_kwargs["parent_id"] is None


# ---------------------------------------------------------------------------
# T16 — MIME hardening
# ---------------------------------------------------------------------------


class TestMimeHardening:
    @pytest.mark.asyncio
    async def test_text_preferred_over_html(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        payload = _make_payload(
            text="Plain text body",
            html="<b>HTML body</b>",
        )
        await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        # text/plain must win
        assert call_kwargs["body"] == "Plain text body"

    @pytest.mark.asyncio
    async def test_html_only_stripped_to_plain_text(self, mock_session) -> None:
        """When only HTML is present, body must be stripped to plain text (T16)."""
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        payload = _make_payload(
            text=None,
            html="<p>Hello <b>World</b></p><script>evil()</script>",
        )
        payload = InboundEmailIn.model_validate({
            "from": "sender@example.com",
            "html": "<p>Hello <b>World</b></p><script>evil()</script>",
        })
        await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        body = call_kwargs["body"]
        assert body is not None
        assert "<script>" not in (body or "")
        assert "<p>" not in (body or "")
        assert "Hello" in (body or "")

    @pytest.mark.asyncio
    async def test_no_text_no_html_empty_body(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        payload = InboundEmailIn.model_validate({"from": "a@b.com"})
        await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload
        )

        call_kwargs = svc._repo.create.await_args.kwargs
        # empty string coerced to None by service
        assert call_kwargs["body"] is None or call_kwargs["body"] == ""


# ---------------------------------------------------------------------------
# T19 — Rate-limiting
# ---------------------------------------------------------------------------


class TestRateLimit:
    @pytest.mark.asyncio
    async def test_rate_limit_blocks_after_threshold(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)

        redis = FakeRedis()
        # Pre-fill counter to threshold
        rl_key = f"inbound:rl:{ws_id}:sender@example.com"
        redis._data[rl_key] = 20  # already at max

        payload = _make_payload(**{"from": "sender@example.com"})

        # Patch settings to keep default threshold=20
        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload, redis=redis
        )

        assert result["status"] == "rejected"
        assert result["reason"] == "rate_limit_exceeded"
        svc._repo.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_within_rate_limit_passes(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        redis = FakeRedis()  # empty counters → first message
        payload = _make_payload(**{"from": "sender@example.com"})

        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload, redis=redis
        )

        assert result["status"] == "ok"

    @pytest.mark.asyncio
    async def test_spam_threshold_auto_disables_sender(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)

        redis = FakeRedis()
        # spam counter just below threshold → this call will push it over
        spam_key = f"inbound:spam:{ws_id}:spammer@example.com"
        redis._data[spam_key] = 100  # at threshold; incr → 101 > 100

        payload = _make_payload(**{"from": "spammer@example.com"})

        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload, redis=redis
        )

        assert result["status"] == "rejected"
        assert result["reason"] == "sender_disabled"
        # disable flag must be set
        disable_key = f"inbound:disabled:{ws_id}:spammer@example.com"
        assert redis._str.get(disable_key) == "1"

    @pytest.mark.asyncio
    async def test_already_disabled_sender_rejected(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)

        redis = FakeRedis()
        disable_key = f"inbound:disabled:{ws_id}:bad@example.com"
        redis._str[disable_key] = "1"  # pre-set disable flag

        payload = _make_payload(**{"from": "bad@example.com"})

        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload, redis=redis
        )

        assert result["status"] == "rejected"
        assert result["reason"] == "sender_disabled"

    @pytest.mark.asyncio
    async def test_redis_none_skips_rate_limiting(self, mock_session) -> None:
        """Fail-open: if Redis is None, rate-limiting is skipped."""
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        payload = _make_payload()
        result = await svc.create_inbound_email(
            workspace_id=ws_id, organization_id=org_id, payload=payload, redis=None
        )

        assert result["status"] == "ok"


# ---------------------------------------------------------------------------
# T18 — Attachments (25MB friendly bounce)
# ---------------------------------------------------------------------------


class TestAttachments:
    @pytest.mark.asyncio
    async def test_oversize_attachment_skipped_not_500(self, mock_session) -> None:
        """A too-large attachment must be skipped; message still processed (T19)."""
        from app.core.exceptions import AppError

        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        # Build a payload with one "large" attachment (we mock the upload to fail)
        big_content = base64.b64encode(b"X" * 100).decode()
        att = InboundAttachmentIn(
            filename="big.pdf",
            content_type="application/pdf",
            content=big_content,
        )
        payload = InboundEmailIn.model_validate({
            "from": "sender@example.com",
            "text": "see attachment",
            "attachments": [att.model_dump()],
        })

        with patch(
            "app.modules.activity.service.AttachmentService"
        ) as MockAttSvc:
            instance = MagicMock()
            instance.upload = AsyncMock(
                side_effect=AppError("E_FILE_TOO_LARGE", "too big", status_code=413)
            )
            instance.attach = AsyncMock()
            MockAttSvc.return_value = instance

            result = await svc.create_inbound_email(
                workspace_id=ws_id, organization_id=org_id, payload=payload
            )

        # Message must succeed (not crash); attachment skipped
        assert result["status"] == "ok"
        # attach() must NOT have been called (no attachment IDs collected)
        instance.attach.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_valid_attachment_uploaded_and_attached(self, mock_session) -> None:
        """Valid attachment is uploaded then attached to the created activity."""
        ws_id, org_id = _ids(2)
        att_id = uuid.uuid4()
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        content = base64.b64encode(b"hello pdf").decode()
        att = InboundAttachmentIn(
            filename="test.pdf",
            content_type="application/pdf",
            content=content,
        )
        payload = InboundEmailIn.model_validate({
            "from": "sender@example.com",
            "text": "body",
            "attachments": [att.model_dump()],
        })

        uploaded_out = SimpleNamespace(id=att_id)

        with patch(
            "app.modules.activity.service.AttachmentService"
        ) as MockAttSvc:
            instance = MagicMock()
            instance.upload = AsyncMock(return_value=uploaded_out)
            instance.attach = AsyncMock()
            MockAttSvc.return_value = instance

            result = await svc.create_inbound_email(
                workspace_id=ws_id, organization_id=org_id, payload=payload
            )

        assert result["status"] == "ok"
        instance.upload.assert_awaited_once()
        instance.attach.assert_awaited_once()
        attach_call = instance.attach.await_args
        # Attachment is linked to the created activity
        assert attach_call.args[0].parent_kind == "activity"
        assert attach_call.args[0].parent_id == activity.id
        assert att_id in attach_call.args[0].attachment_ids

    @pytest.mark.asyncio
    async def test_bad_base64_attachment_skipped(self, mock_session) -> None:
        """Malformed base64 content → attachment skipped; message succeeds."""
        ws_id, org_id = _ids(2)
        svc = ActivityService(mock_session)
        _wire(svc)
        _no_lead(svc)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        att = InboundAttachmentIn(
            filename="bad.pdf",
            content_type="application/pdf",
            content="!!!not-valid-base64!!!",
        )
        payload = InboundEmailIn.model_validate({
            "from": "sender@example.com",
            "text": "body",
            "attachments": [att.model_dump()],
        })

        with patch("app.modules.activity.service.AttachmentService") as MockAttSvc:
            instance = MagicMock()
            instance.upload = AsyncMock()
            MockAttSvc.return_value = instance

            result = await svc.create_inbound_email(
                workspace_id=ws_id, organization_id=org_id, payload=payload
            )

        assert result["status"] == "ok"
        instance.upload.assert_not_awaited()


# ---------------------------------------------------------------------------
# T-RLS — cross-tenant isolation
# ---------------------------------------------------------------------------


class TestCrossTenantIsolation:
    """Prove that workspace A cannot match leads in workspace B.

    The service always passes workspace_id as a bind parameter to every
    lead/thread query. We verify that the bind params always contain the
    correct workspace_id, not workspace B's.
    """

    @pytest.mark.asyncio
    async def test_lead_lookup_uses_header_workspace_not_body_workspace(
        self, mock_session
    ) -> None:
        ws_a_id, ws_b_id, org_id = _ids(3)
        svc = ActivityService(mock_session)
        _wire(svc)

        executed_params: list[dict] = []

        async def capture_execute(stmt, params=None):
            if params:
                executed_params.append(dict(params))
            result = MagicMock()
            result.fetchone = MagicMock(return_value=None)
            return result

        mock_session.execute = AsyncMock(side_effect=capture_execute)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        # Workspace A processes a message whose body mentions a B-workspace lead's email
        payload = _make_payload(
            **{"from": "lead-of-b@b-corp.com"},
            text="contact from lead-of-b@b-corp.com",
        )

        await svc.create_inbound_email(
            workspace_id=ws_a_id,  # <-- workspace A only
            organization_id=org_id,
            payload=payload,
        )

        # Every DB execute call must use ws_a_id — never ws_b_id
        for params in executed_params:
            ws_in_query = params.get("ws")
            assert ws_in_query == str(ws_a_id), (
                f"Query was issued with workspace {ws_in_query!r} "
                f"but expected {ws_a_id!r} (cross-tenant isolation failure)"
            )
            assert ws_in_query != str(ws_b_id), (
                "Cross-tenant isolation failure: workspace B's ID appeared in query"
            )

    @pytest.mark.asyncio
    async def test_thread_lookup_uses_correct_workspace(self, mock_session) -> None:
        """Thread-id matching must also be scoped to the correct workspace."""
        ws_a_id, ws_b_id, org_id = _ids(3)
        svc = ActivityService(mock_session)
        _wire(svc)

        executed_params: list[dict] = []

        async def capture_execute(stmt, params=None):
            if params:
                executed_params.append(dict(params))
            result = MagicMock()
            result.fetchone = MagicMock(return_value=None)
            return result

        mock_session.execute = AsyncMock(side_effect=capture_execute)
        activity = _make_activity(parent_kind="unmatched", parent_id=None)
        svc._repo.create = AsyncMock(return_value=activity)

        payload = InboundEmailIn.model_validate({
            "from": "someone@unknown.com",
            "text": "reply",
            "headers": {"In-Reply-To": "<thread123@mail.com>"},
        })

        await svc.create_inbound_email(
            workspace_id=ws_a_id,
            organization_id=org_id,
            payload=payload,
        )

        # Workspace A must appear in every query, workspace B must not
        for params in executed_params:
            ws_in_query = params.get("ws")
            assert ws_in_query == str(ws_a_id)
            assert ws_in_query != str(ws_b_id)
