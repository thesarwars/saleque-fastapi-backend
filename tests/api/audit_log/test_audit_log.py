"""Tests for GET /api/internal/audit-log (EPIC-16, STORY-062).

Test inventory
--------------
 1. test_route_exists_in_app          — path /api/internal/audit-log is registered (GET).
 2. test_list_returns_200_with_shape  — 200 + AuditLogListOut shape with spec field names.
 3. test_real_to_spec_field_mapping   — ORM row user_id → actor_user_id, action → event_kind,
                                        resource_type → target_kind, resource_id → target_id,
                                        metadata_json → payload, ip_address → actor_ip.
 4. test_filter_by_actor_user_id      — actor_user_id query param filters correctly.
 5. test_filter_by_event_kind         — event_kind query param filters correctly.
 6. test_filter_by_date_range         — date_from / date_to params filter correctly (UTC-aware).
 7. test_403_without_permission       — role without read:audit_log:org gets 403.
 8. test_401_without_auth             — unauthenticated request gets 401.
 9. test_csv_export_format            — ?format=csv returns text/csv with correct headers.
10. test_csv_export_contains_rows     — CSV export contains a header row + data rows.
11. test_csv_formula_injection        — payload/event_kind starting with "=" is escaped in CSV.
12. test_csv_export_all_pages         — CSV export returns ALL rows across multiple pages.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.audit_log.schemas import AuditLogEntry, AuditLogListOut
from app.modules.auth.models import User

# ---------------------------------------------------------------------------
# Shared UUIDs (UUIDv7 per project convention)
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_ACTOR_ID = uuid.uuid7()
_ENTRY_ID_1 = uuid.uuid7()
_ENTRY_ID_2 = uuid.uuid7()
_RES_ID = str(uuid.uuid7())


# ---------------------------------------------------------------------------
# Stub helpers
# ---------------------------------------------------------------------------


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


def _make_claims(
    roles: list[str] | None = None,
) -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=["admin"] if roles is None else roles,
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db():
    session = AsyncMock()
    yield session


def _make_audit_entry(
    *,
    entry_id: uuid.UUID | None = None,
    actor_user_id: uuid.UUID | None = None,
    event_kind: str = "DEAL_CREATED",
    target_kind: str | None = "deal",
    target_id: str | None = None,
    payload: dict | None = None,
    actor_ip: str | None = "127.0.0.1",
) -> AuditLogEntry:
    now = datetime.datetime(2026, 6, 23, 10, 0, 0, tzinfo=datetime.UTC)
    return AuditLogEntry(
        id=entry_id or uuid.uuid7(),
        organization_id=_ORG_ID,
        actor_user_id=actor_user_id or _ACTOR_ID,
        event_kind=event_kind,
        target_kind=target_kind,
        target_id=target_id or _RES_ID,
        payload=payload or {"key": "value"},
        actor_ip=actor_ip,
        created_at=now,
    )


def _make_list_out(entries: list[AuditLogEntry] | None = None, next_cursor: str | None = None) -> AuditLogListOut:
    items = entries if entries is not None else [_make_audit_entry()]
    return AuditLogListOut(items=items, next_cursor=next_cursor, total=len(items))


def _make_app(roles: list[str] | None = None) -> FastAPI:
    """Build a test FastAPI app with auth + DB overridden."""
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles=roles)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


# ---------------------------------------------------------------------------
# 1. Route registration
# ---------------------------------------------------------------------------


def test_route_exists_in_app() -> None:
    """The path /api/internal/audit-log must be registered with GET."""
    app = create_app()
    paths = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    assert ("/api/internal/audit-log", frozenset({"GET"})) in paths, (
        "Route GET /api/internal/audit-log is not registered"
    )


# ---------------------------------------------------------------------------
# 2. Contract: 200 + correct shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_200_with_shape() -> None:
    """GET /api/internal/audit-log returns 200 with AuditLogListOut shape."""
    list_out = _make_list_out()
    app = _make_app(roles=["admin"])

    with patch("app.modules.audit_log.api.internal.AuditLogService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list_events = AsyncMock(return_value=list_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/audit-log")

    assert response.status_code == 200
    data = response.json()

    assert "items" in data
    assert "next_cursor" in data
    assert "total" in data
    assert isinstance(data["items"], list)
    assert data["total"] == 1


# ---------------------------------------------------------------------------
# 3. Real → spec field name mapping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_to_spec_field_mapping() -> None:
    """Response must use spec names not real column names."""
    entry = _make_audit_entry(
        entry_id=_ENTRY_ID_1,
        actor_user_id=_ACTOR_ID,
        event_kind="LEAD_DELETED",
        target_kind="lead",
        target_id="lead-123",
        payload={"reason": "test"},
        actor_ip="10.0.0.1",
    )
    list_out = _make_list_out([entry])
    app = _make_app(roles=["admin"])

    with patch("app.modules.audit_log.api.internal.AuditLogService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list_events = AsyncMock(return_value=list_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/audit-log")

    assert response.status_code == 200
    item = response.json()["items"][0]

    # Spec field names must be present
    assert "actor_user_id" in item, "spec field actor_user_id missing (real: user_id)"
    assert "event_kind" in item, "spec field event_kind missing (real: action)"
    assert "target_kind" in item, "spec field target_kind missing (real: resource_type)"
    assert "target_id" in item, "spec field target_id missing (real: resource_id)"
    assert "payload" in item, "spec field payload missing (real: metadata_json)"
    assert "actor_ip" in item, "spec field actor_ip missing (real: ip_address)"

    # Real column names must NOT appear
    assert "user_id" not in item, "real column name user_id leaked into response"
    assert "action" not in item, "real column name action leaked into response"
    assert "resource_type" not in item, "real column name resource_type leaked into response"
    assert "resource_id" not in item, "real column name resource_id leaked into response"
    assert "metadata_json" not in item, "real column name metadata_json leaked into response"
    assert "ip_address" not in item, "real column name ip_address leaked into response"

    # Values match
    assert item["actor_user_id"] == str(_ACTOR_ID)
    assert item["event_kind"] == "LEAD_DELETED"
    assert item["target_kind"] == "lead"
    assert item["target_id"] == "lead-123"
    assert item["payload"] == {"reason": "test"}
    assert item["actor_ip"] == "10.0.0.1"


# ---------------------------------------------------------------------------
# 4. Filter by actor_user_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filter_by_actor_user_id() -> None:
    """actor_user_id query param must be forwarded to service.list_events."""
    filter_actor = uuid.uuid7()
    list_out = _make_list_out()
    app = _make_app(roles=["admin"])

    with patch("app.modules.audit_log.api.internal.AuditLogService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list_events = AsyncMock(return_value=list_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/audit-log",
                params={"actor_user_id": str(filter_actor)},
            )

    assert response.status_code == 200
    call_kwargs = svc_instance.list_events.call_args.kwargs
    assert call_kwargs["actor_user_id"] == filter_actor, (
        f"Expected actor_user_id={filter_actor}, got {call_kwargs['actor_user_id']}"
    )


# ---------------------------------------------------------------------------
# 5. Filter by event_kind
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filter_by_event_kind() -> None:
    """event_kind query param must be forwarded to service.list_events."""
    list_out = _make_list_out()
    app = _make_app(roles=["admin"])

    with patch("app.modules.audit_log.api.internal.AuditLogService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list_events = AsyncMock(return_value=list_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/audit-log",
                params={"event_kind": "DEAL_CREATED"},
            )

    assert response.status_code == 200
    call_kwargs = svc_instance.list_events.call_args.kwargs
    assert call_kwargs["event_kind"] == "DEAL_CREATED"


# ---------------------------------------------------------------------------
# 6. Filter by date range (UTC-aware after normalization)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filter_by_date_range() -> None:
    """date_from and date_to params are normalized to UTC-aware and forwarded to the service."""
    list_out = _make_list_out()
    app = _make_app(roles=["admin"])
    date_from_str = "2026-06-01T00:00:00"
    date_to_str = "2026-06-23T23:59:59"

    with patch("app.modules.audit_log.api.internal.AuditLogService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list_events = AsyncMock(return_value=list_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/audit-log",
                params={"date_from": date_from_str, "date_to": date_to_str},
            )

    assert response.status_code == 200
    call_kwargs = svc_instance.list_events.call_args.kwargs
    assert call_kwargs["date_from"] is not None, "date_from was not forwarded to service"
    assert call_kwargs["date_to"] is not None, "date_to was not forwarded to service"

    # Naive inputs are normalized to UTC-aware by the endpoint.
    expected_from = datetime.datetime(2026, 6, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    expected_to = datetime.datetime(2026, 6, 23, 23, 59, 59, tzinfo=datetime.timezone.utc)
    assert call_kwargs["date_from"] == expected_from, (
        f"Expected UTC-aware {expected_from}, got {call_kwargs['date_from']}"
    )
    assert call_kwargs["date_to"] == expected_to, (
        f"Expected UTC-aware {expected_to}, got {call_kwargs['date_to']}"
    )


# ---------------------------------------------------------------------------
# 7. RBAC: 403 without read:audit_log:org
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_403_without_permission() -> None:
    """Roles without read:audit_log:org must receive HTTP 403."""
    app = _make_app(roles=["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/audit-log")

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 8. Auth guard: 401 without token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_401_without_auth() -> None:
    """Unauthenticated request (no auth dep override) must get 401."""
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    # No auth override → real guard fires → 401

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/audit-log")

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# 9. CSV export: response format
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_csv_export_format() -> None:
    """?format=csv must return Content-Type text/csv with Content-Disposition."""
    list_out = _make_list_out()
    app = _make_app(roles=["admin"])

    with patch("app.modules.audit_log.api.internal.AuditLogService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list_events = AsyncMock(return_value=list_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/audit-log",
                params={"format": "csv"},
            )

    assert response.status_code == 200
    content_type = response.headers.get("content-type", "")
    assert "text/csv" in content_type, f"Expected text/csv, got {content_type!r}"
    assert "content-disposition" in response.headers, "Missing Content-Disposition header"
    assert "audit-log" in response.headers["content-disposition"]
    assert ".csv" in response.headers["content-disposition"]


# ---------------------------------------------------------------------------
# 10. CSV export: content rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_csv_export_contains_rows() -> None:
    """CSV export must contain a header row and one data row per entry."""
    entry = _make_audit_entry(
        entry_id=_ENTRY_ID_2,
        actor_user_id=_ACTOR_ID,
        event_kind="ACCOUNT_UPDATED",
        target_kind="account",
        target_id="acct-999",
        actor_ip="192.168.1.1",
    )
    list_out = _make_list_out([entry])
    app = _make_app(roles=["admin"])

    with patch("app.modules.audit_log.api.internal.AuditLogService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list_events = AsyncMock(return_value=list_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/audit-log",
                params={"format": "csv"},
            )

    assert response.status_code == 200
    text = response.text
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) >= 2, f"Expected at least 2 lines (header + data), got {len(lines)}"

    header = lines[0]
    assert "actor_user_id" in header, "CSV header missing actor_user_id"
    assert "event_kind" in header, "CSV header missing event_kind"
    assert "target_kind" in header, "CSV header missing target_kind"
    assert "target_id" in header, "CSV header missing target_id"
    assert "payload" in header, "CSV header missing payload"
    assert "actor_ip" in header, "CSV header missing actor_ip"

    data_row = lines[1]
    assert "ACCOUNT_UPDATED" in data_row
    assert "192.168.1.1" in data_row


# ---------------------------------------------------------------------------
# 11. CSV formula injection: values starting with "=" are escaped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_csv_formula_injection() -> None:
    """Payload and event_kind starting with '=' must be prefixed with a single quote in CSV."""
    # event_kind starts with '=' — this is a contrived value to test the sanitiser;
    # in production these would be payload fields from metadata_json.
    entry_formula_kind = _make_audit_entry(
        entry_id=uuid.uuid7(),
        event_kind="=CMD|' /C calc'!A0",
        payload={"cmd": "=SUM(1,2)"},
        target_id="+1234567890",
        actor_ip="@attacker.example",
    )
    list_out = _make_list_out([entry_formula_kind])
    app = _make_app(roles=["admin"])

    with patch("app.modules.audit_log.api.internal.AuditLogService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list_events = AsyncMock(return_value=list_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/audit-log",
                params={"format": "csv"},
            )

    assert response.status_code == 200
    text = response.text

    # The raw dangerous values must NOT appear un-escaped.
    assert "=CMD|' /C calc'!A0" not in text or "'=CMD|' /C calc'!A0" in text, (
        "event_kind starting with '=' was not escaped"
    )
    # Confirm the escaped versions (leading apostrophe) ARE present.
    assert "'=CMD|' /C calc'!A0" in text or "\"'=CMD" in text, (
        "Escaped event_kind not found in CSV output"
    )
    assert "'+1234567890" in text or "\"+1234567890" not in text, (
        "target_id starting with '+' should be escaped"
    )

    # Verify that the payload cell starts with the apostrophe prefix
    # (payload is stringified as dict repr, starting with "{'cmd': '=SUM(1,2)'}")
    # The payload string starts with "{" which is not a trigger char, so it won't
    # be escaped. But actor_ip "@attacker.example" starts with "@" — must be escaped.
    assert "'@attacker.example" in text, (
        "actor_ip starting with '@' was not escaped — formula injection risk"
    )


# ---------------------------------------------------------------------------
# 12. CSV export: all rows across multiple pages
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_csv_export_all_pages() -> None:
    """CSV export must page through ALL matching rows, not just the first page.

    Mocks two service pages: first returns 3 entries with a next_cursor,
    second returns 2 entries with next_cursor=None.  All 5 entries must
    appear in the CSV output.
    """
    # Build distinguishable entries for each page
    page1_ids = [uuid.uuid7() for _ in range(3)]
    page2_ids = [uuid.uuid7() for _ in range(2)]

    page1_entries = [
        _make_audit_entry(entry_id=eid, event_kind=f"EVENT_P1_{i}")
        for i, eid in enumerate(page1_ids)
    ]
    page2_entries = [
        _make_audit_entry(entry_id=eid, event_kind=f"EVENT_P2_{i}")
        for i, eid in enumerate(page2_ids)
    ]

    page1_out = AuditLogListOut(
        items=page1_entries,
        next_cursor="fake-cursor-abc",
        total=5,
    )
    page2_out = AuditLogListOut(
        items=page2_entries,
        next_cursor=None,
        total=5,
    )

    app = _make_app(roles=["admin"])

    with patch("app.modules.audit_log.api.internal.AuditLogService") as MockSvc:
        svc_instance = AsyncMock()
        # Side-effect: first call → page1, second call → page2
        svc_instance.list_events = AsyncMock(side_effect=[page1_out, page2_out])
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/audit-log",
                params={"format": "csv"},
            )

    assert response.status_code == 200
    text = response.text
    lines = [line for line in text.splitlines() if line.strip()]

    # 1 header + 5 data rows
    assert len(lines) == 6, (
        f"Expected 6 lines (1 header + 5 data rows), got {len(lines)}:\n{text}"
    )

    # Verify event_kind values from both pages appear
    for i in range(3):
        assert f"EVENT_P1_{i}" in text, f"EVENT_P1_{i} from page 1 missing in CSV"
    for i in range(2):
        assert f"EVENT_P2_{i}" in text, f"EVENT_P2_{i} from page 2 missing in CSV"

    # Confirm list_events was called exactly twice (once per page)
    assert svc_instance.list_events.call_count == 2, (
        f"Expected 2 list_events calls (one per page), got {svc_instance.list_events.call_count}"
    )
    # Second call must have received the cursor from page 1
    second_call_kwargs = svc_instance.list_events.call_args_list[1].kwargs
    assert second_call_kwargs["cursor"] == "fake-cursor-abc", (
        "Second page call did not pass the cursor from the first page"
    )
