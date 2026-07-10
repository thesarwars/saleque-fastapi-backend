"""Unit tests — first_name/last_name split + full_name compose on leads.

Covers the write paths that compose ``full_name`` from the split parts:
  1. LeadRepository.create — composes full_name from first/last.
  2. LeadService.create — forwards the schema's parts to the repository.
  3. LeadService.update — recomposes full_name when any name part changes.
  4. LeadService.import_row — the mapped-column CSV import path: explicit
     first_name/last_name columns win; otherwise a mapped full_name column is
     split via app.core.name_utils.split_full_name.

All sessions/repos are mocked (no DB required), matching the style in
tests/unit/modules/lead/test_trash_lifecycle.py.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from app.modules.lead.repository import LeadRepository
from app.modules.lead.schemas import LeadCreateIn
from app.modules.lead.service import LeadService


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.flush = AsyncMock()
    return session


# ---------------------------------------------------------------------------
# LeadRepository.create — composes full_name
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repo_create_composes_full_name(mock_session: AsyncMock) -> None:
    repo = LeadRepository(mock_session)
    lead = await repo.create(
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
        first_name="Jane",
        last_name="Doe",
    )
    assert lead.first_name == "Jane"
    assert lead.last_name == "Doe"
    assert lead.full_name == "Jane Doe"
    mock_session.add.assert_called_once_with(lead)


# ---------------------------------------------------------------------------
# LeadService.create — schema -> repo wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_create_forwards_parts_and_composes_full_name(
    mock_session: AsyncMock,
) -> None:
    svc = LeadService(mock_session)
    payload = LeadCreateIn(first_name="Bob", last_name="Jones")

    lead = await svc.create(
        payload,
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
    )

    assert lead.first_name == "Bob"
    assert lead.last_name == "Jones"
    assert lead.full_name == "Bob Jones"


# ---------------------------------------------------------------------------
# LeadService.update — recomposes full_name when name parts change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_recomposes_full_name_on_last_name_change(mock_session: AsyncMock) -> None:
    svc = LeadService(mock_session)
    workspace_id = uuid.uuid7()
    lead_id = uuid.uuid7()

    existing = await LeadRepository(mock_session).create(
        organization_id=uuid.uuid7(),
        workspace_id=workspace_id,
        owner_user_id=uuid.uuid7(),
        first_name="Jane",
        last_name="Doe",
    )
    existing.id = lead_id

    svc._repo.get = AsyncMock(return_value=existing)
    svc._tag_repo.get_for_record = AsyncMock(return_value=[])
    svc._repo.update = AsyncMock(return_value=existing)

    from app.modules.lead.schemas import LeadUpdateIn

    updated = await svc.update(
        lead_id, LeadUpdateIn(last_name="Smith"), workspace_id=workspace_id
    )

    assert updated is existing
    svc._repo.update.assert_awaited_once()
    call_kwargs = svc._repo.update.await_args.kwargs
    assert call_kwargs["last_name"] == "Smith"
    assert call_kwargs["full_name"] == "Jane Smith"


@pytest.mark.asyncio
async def test_update_without_name_fields_does_not_touch_full_name(
    mock_session: AsyncMock,
) -> None:
    svc = LeadService(mock_session)
    workspace_id = uuid.uuid7()
    lead_id = uuid.uuid7()

    existing = await LeadRepository(mock_session).create(
        organization_id=uuid.uuid7(),
        workspace_id=workspace_id,
        owner_user_id=uuid.uuid7(),
        first_name="Jane",
        last_name="Doe",
    )
    existing.id = lead_id

    svc._repo.get = AsyncMock(return_value=existing)
    svc._tag_repo.get_for_record = AsyncMock(return_value=[])
    svc._repo.update = AsyncMock(return_value=existing)

    from app.modules.lead.schemas import LeadUpdateIn

    await svc.update(lead_id, LeadUpdateIn(status="Hot"), workspace_id=workspace_id)

    call_kwargs = svc._repo.update.await_args.kwargs
    assert "full_name" not in call_kwargs
    assert call_kwargs == {"status": "Hot"}


# ---------------------------------------------------------------------------
# LeadService.import_row — CSV mapped-column import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_import_row_ignores_a_full_name_column(mock_session: AsyncMock) -> None:
    """full_name is derived, not importable — the CSV must carry both name parts.

    (LeadService.import_csv, the legacy direct-upload endpoint, still splits a
    single name column; only the mapped wizard import requires the pair.)
    """
    svc = LeadService(mock_session)

    status, record_id, error = await svc.import_row(
        {"full_name": "Mary Jane Watson"},
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
    )

    assert status == "error"
    assert record_id is None
    assert error == "first_name and last_name are required"


@pytest.mark.asyncio
async def test_import_row_requires_both_name_parts(mock_session: AsyncMock) -> None:
    """first_name alone is not enough — last_name is required too."""
    svc = LeadService(mock_session)

    status, _record_id, error = await svc.import_row(
        {"first_name": "Peter"},
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
    )

    assert status == "error"
    assert error == "first_name and last_name are required"


@pytest.mark.asyncio
async def test_import_row_requires_an_email_or_a_phone(mock_session: AsyncMock) -> None:
    """The write path enforces the contact rule, not just the preview validator."""
    svc = LeadService(mock_session)

    status, record_id, error = await svc.import_row(
        {"first_name": "Peter", "last_name": "Parker"},
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
    )

    assert status == "error"
    assert record_id is None
    assert error == "a lead needs an email or a phone"


@pytest.mark.asyncio
async def test_import_row_accepts_a_phone_without_an_email(mock_session: AsyncMock) -> None:
    svc = LeadService(mock_session)
    svc._repo.find_by_email = AsyncMock(return_value=None)
    svc._repo.find_by_name_account = AsyncMock(return_value=None)

    status, _record_id, error = await svc.import_row(
        {"first_name": "Peter", "last_name": "Parker", "phone": "+8801712345678"},
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
    )

    assert status == "created"
    assert error is None


async def _import_and_capture(svc: LeadService, values: dict, **kwargs):
    svc._repo.find_by_email = AsyncMock(return_value=None)
    svc._repo.find_by_name_account = AsyncMock(return_value=None)
    created: list = []
    real_create = svc._repo.create

    async def _capture(**kw):
        lead = await real_create(**kw)
        created.append(lead)
        return lead

    svc._repo.create = _capture
    await svc.import_row(
        values,
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
        **kwargs,
    )
    return created[0]


@pytest.mark.asyncio
async def test_import_row_normalises_a_local_phone_using_the_workspace_region(
    mock_session: AsyncMock,
) -> None:
    lead = await _import_and_capture(
        LeadService(mock_session),
        {"first_name": "Peter", "last_name": "Parker", "phone": "01712345678"},
        default_region="BD",
    )
    assert lead.phone == "+8801712345678"


@pytest.mark.asyncio
async def test_import_row_leaves_a_phone_alone_when_the_region_makes_it_invalid(
    mock_session: AsyncMock,
) -> None:
    """A Bangladeshi number in a US workspace must not become a bogus +1."""
    lead = await _import_and_capture(
        LeadService(mock_session),
        {"first_name": "Peter", "last_name": "Parker", "phone": "01712345678"},
        default_region="US",
    )
    assert lead.phone == "01712345678"


@pytest.mark.asyncio
async def test_import_row_normalises_the_linkedin_url(mock_session: AsyncMock) -> None:
    lead = await _import_and_capture(
        LeadService(mock_session),
        {
            "first_name": "Peter",
            "last_name": "Parker",
            "email": "peter@x.io",
            "linkedin_url": "linkedin.com/in/peter?trk=copy",
        },
    )
    assert lead.linkedin_url == "https://linkedin.com/in/peter"


@pytest.mark.asyncio
async def test_import_row_composes_full_name_from_the_pair(mock_session: AsyncMock) -> None:
    """Explicit first_name/last_name columns compose the derived full_name."""
    svc = LeadService(mock_session)
    svc._repo.find_by_email = AsyncMock(return_value=None)
    svc._repo.find_by_name_account = AsyncMock(return_value=None)

    created_leads: list = []
    real_create = svc._repo.create

    async def _capture_create(**kwargs):
        lead = await real_create(**kwargs)
        created_leads.append(lead)
        return lead

    svc._repo.create = _capture_create

    status, record_id, error = await svc.import_row(
        {"first_name": "Peter", "last_name": "Parker", "email": "peter@dailybugle.com"},
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
    )

    assert status == "created"
    assert error is None
    assert len(created_leads) == 1
    lead = created_leads[0]
    assert lead.first_name == "Peter"
    assert lead.last_name == "Parker"
    assert lead.full_name == "Peter Parker"


@pytest.mark.asyncio
async def test_import_row_missing_name_is_error(mock_session: AsyncMock) -> None:
    svc = LeadService(mock_session)

    status, record_id, error = await svc.import_row(
        {"email": "nobody@example.com"},
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
    )

    assert status == "error"
    assert record_id is None
    assert error == "first_name and last_name are required"


# ---------------------------------------------------------------------------
# LeadService.import_csv — legacy direct-upload endpoint (single name column)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_import_csv_splits_full_name_column(mock_session: AsyncMock) -> None:
    svc = LeadService(mock_session)
    csv_bytes = b"full_name,email\nMary Jane Watson,mj@example.com\n"

    result = await svc.import_csv(
        csv_bytes,
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
    )

    assert result.imported == 1
    assert result.failed == 0
    assert result.results[0].ok is True
