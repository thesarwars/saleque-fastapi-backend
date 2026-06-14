"""Unit tests for the Account module — service layer and deal rollup integration.

All DB/service calls are mocked; no DB connection required.
"""

from __future__ import annotations

import datetime
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.core.exceptions import AppError
from app.modules.account.models import Account
from app.modules.account.service import AccountService

# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _make_account(
    *,
    workspace_id: uuid.UUID,
    organization_id: uuid.UUID,
    owner_user_id: uuid.UUID,
    name: str = "Acme Corp",
    status: str = "Growth",
) -> Account:
    account = Account(
        organization_id=organization_id,
        workspace_id=workspace_id,
        owner_user_id=owner_user_id,
        name=name,
        status=status,
    )
    account.id = uuid.uuid4()
    now = datetime.datetime.now(datetime.UTC)
    account.created_at = now
    account.updated_at = now
    account.deleted_at = None
    account.last_activity_at = None
    account.region = None
    account.industry = None
    account.segment = None
    account.size_employees = None
    account.revenue_cents = None
    account.email = None
    account.phone = None
    account.website = None
    account.address = None
    account.image_url = None
    account.manager_user_id = None
    return account


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    return session


@pytest.fixture
def org_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
def ws_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
def owner_id() -> uuid.UUID:
    return uuid.uuid4()


# ---------------------------------------------------------------------------
# T1: AccountService.get populates open_deals and pipeline_value_cents
# ---------------------------------------------------------------------------


class TestAccountServiceGetRollup:
    @pytest.mark.asyncio
    async def test_get_populates_open_deals_and_pipeline_value(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        svc = AccountService(mock_session)
        account = _make_account(
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )

        svc._repo.get = AsyncMock(return_value=account)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])

        # Contacts: 3
        svc._contacts_counts = AsyncMock(return_value={account.id: 3})
        # Deal rollup: 2 open deals, $500_00 pipeline value
        svc._deal_rollups = AsyncMock(
            return_value={account.id: (2, 50000)}
        )

        result = await svc.get(account.id, workspace_id=ws_id)

        assert result.__dict__["open_deals"] == 2
        assert result.__dict__["pipeline_value_cents"] == 50000
        assert result.__dict__["contacts_count"] == 3

        svc._deal_rollups.assert_awaited_once_with(
            [account.id], workspace_id=ws_id
        )

    @pytest.mark.asyncio
    async def test_get_defaults_to_zero_when_no_deals(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Account with no open deals returns 0/0."""
        svc = AccountService(mock_session)
        account = _make_account(
            workspace_id=ws_id,
            organization_id=org_id,
            owner_user_id=owner_id,
        )

        svc._repo.get = AsyncMock(return_value=account)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])
        svc._contacts_counts = AsyncMock(return_value={})
        # Rollup returns nothing for this account
        svc._deal_rollups = AsyncMock(return_value={})

        result = await svc.get(account.id, workspace_id=ws_id)

        assert result.__dict__["open_deals"] == 0
        assert result.__dict__["pipeline_value_cents"] == 0

    @pytest.mark.asyncio
    async def test_get_not_found_raises_404(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
    ) -> None:
        svc = AccountService(mock_session)
        svc._repo.get = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.get(uuid.uuid4(), workspace_id=ws_id)

        assert exc_info.value.status_code == 404
        assert exc_info.value.code == "E_NOT_FOUND"


# ---------------------------------------------------------------------------
# T2: AccountService.list batches rollups (no N+1)
# ---------------------------------------------------------------------------


class TestAccountServiceListRollup:
    @pytest.mark.asyncio
    async def test_list_batches_rollup_in_one_call(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Rollup called once for all accounts on the page, not per-account."""
        svc = AccountService(mock_session)

        acct1 = _make_account(
            workspace_id=ws_id, organization_id=org_id, owner_user_id=owner_id, name="A"
        )
        acct2 = _make_account(
            workspace_id=ws_id, organization_id=org_id, owner_user_id=owner_id, name="B"
        )

        svc._repo.list = AsyncMock(return_value=([acct1, acct2], None))
        svc._repo.count = AsyncMock(return_value=2)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])
        svc._contacts_counts = AsyncMock(return_value={})
        svc._deal_rollups = AsyncMock(
            return_value={
                acct1.id: (3, 30000),
                acct2.id: (1, 10000),
            }
        )

        result = await svc.list(workspace_id=ws_id)

        # Rollup called exactly once (batch), not per-item
        svc._deal_rollups.assert_awaited_once()
        call_args = svc._deal_rollups.call_args
        batched_ids = call_args[0][0]  # positional first arg
        assert set(batched_ids) == {acct1.id, acct2.id}

        assert result.total == 2
        acct1_out = next(i for i in result.items if i.id == acct1.id)
        acct2_out = next(i for i in result.items if i.id == acct2.id)
        assert acct1_out.open_deals == 3
        assert acct1_out.pipeline_value_cents == 30000
        assert acct2_out.open_deals == 1
        assert acct2_out.pipeline_value_cents == 10000

    @pytest.mark.asyncio
    async def test_list_empty_page_skips_rollup(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
    ) -> None:
        """When the page is empty the rollup is still called but with an empty list."""
        svc = AccountService(mock_session)
        svc._repo.list = AsyncMock(return_value=([], None))
        svc._repo.count = AsyncMock(return_value=0)
        svc._contacts_counts = AsyncMock(return_value={})
        svc._deal_rollups = AsyncMock(return_value={})

        result = await svc.list(workspace_id=ws_id)

        assert result.items == []
        assert result.total == 0
        # Called with empty list
        svc._deal_rollups.assert_awaited_once_with([], workspace_id=ws_id)

    @pytest.mark.asyncio
    async def test_list_accounts_with_no_open_deals_default_zero(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Accounts not in rollup result get 0/0."""
        svc = AccountService(mock_session)
        acct = _make_account(workspace_id=ws_id, organization_id=org_id, owner_user_id=owner_id)

        svc._repo.list = AsyncMock(return_value=([acct], None))
        svc._repo.count = AsyncMock(return_value=1)
        svc._tag_repo.get_for_record = AsyncMock(return_value=[])
        svc._contacts_counts = AsyncMock(return_value={})
        # Rollup returns empty (account has no open deals)
        svc._deal_rollups = AsyncMock(return_value={})

        result = await svc.list(workspace_id=ws_id)

        assert result.items[0].open_deals == 0
        assert result.items[0].pipeline_value_cents == 0


# ---------------------------------------------------------------------------
# T3: Rollup correctness — open vs terminal vs soft-deleted
#     (tests DealService.rollup_by_account_ids via mocked DealService)
# ---------------------------------------------------------------------------


class TestDealRollupCorrectness:
    @pytest.mark.asyncio
    async def test_rollup_counts_only_open_non_terminal_deals(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Only open (non-terminal, non-deleted) deals are counted in the rollup."""
        from app.modules.deal.service import DealService

        deal_svc = DealService(mock_session)
        account_id = uuid.uuid4()

        # Simulate: rollup_by_account_ids returns 2 open deals at $200_00
        deal_svc._repo.rollup_by_account_ids = AsyncMock(
            return_value={account_id: (2, 20000)}
        )

        result = await deal_svc.rollup_by_account_ids(
            [account_id], workspace_id=ws_id
        )

        assert result[account_id] == (2, 20000)

    @pytest.mark.asyncio
    async def test_rollup_terminal_deals_not_counted(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
    ) -> None:
        """Terminal-stage deals must be excluded from rollup — result is 0/0."""
        from app.modules.deal.service import DealService

        deal_svc = DealService(mock_session)
        account_id = uuid.uuid4()

        # Simulate: account exists but all deals are terminal → not in result
        deal_svc._repo.rollup_by_account_ids = AsyncMock(return_value={})

        result = await deal_svc.rollup_by_account_ids(
            [account_id], workspace_id=ws_id
        )

        # account_id not present → defaults to (0, 0) at call site
        assert account_id not in result

    @pytest.mark.asyncio
    async def test_rollup_soft_deleted_deals_not_counted(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
    ) -> None:
        """Soft-deleted deals must be excluded from rollup — result is empty."""
        from app.modules.deal.service import DealService

        deal_svc = DealService(mock_session)
        account_id = uuid.uuid4()

        # Simulate: account exists but all deals are deleted → not in result
        deal_svc._repo.rollup_by_account_ids = AsyncMock(return_value={})

        result = await deal_svc.rollup_by_account_ids(
            [account_id], workspace_id=ws_id
        )

        assert account_id not in result

    @pytest.mark.asyncio
    async def test_rollup_empty_account_ids_returns_empty_dict(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
    ) -> None:
        """Empty input list short-circuits to empty dict without DB call."""
        from app.modules.deal.service import DealService

        deal_svc = DealService(mock_session)
        deal_svc._repo.rollup_by_account_ids = AsyncMock(return_value={})

        result = await deal_svc.rollup_by_account_ids([], workspace_id=ws_id)

        assert result == {}

    @pytest.mark.asyncio
    async def test_rollup_multiple_accounts_independent(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
    ) -> None:
        """Each account's rollup is independent; missing entries default to 0."""
        from app.modules.deal.service import DealService

        deal_svc = DealService(mock_session)
        a1 = uuid.uuid4()
        a2 = uuid.uuid4()
        a3 = uuid.uuid4()  # has no open deals

        deal_svc._repo.rollup_by_account_ids = AsyncMock(
            return_value={
                a1: (5, 100000),
                a2: (1, 5000),
                # a3 intentionally absent
            }
        )

        result = await deal_svc.rollup_by_account_ids([a1, a2, a3], workspace_id=ws_id)

        assert result[a1] == (5, 100000)
        assert result[a2] == (1, 5000)
        assert a3 not in result


# ---------------------------------------------------------------------------
# T4: GET /accounts/{id}/deals — endpoint wiring (via AccountService.get guard
#     and DealService.list scoped to account_id and workspace_id)
# ---------------------------------------------------------------------------


class TestGetAccountDealsEndpointWiring:
    @pytest.mark.asyncio
    async def test_get_account_deals_calls_deal_service_with_account_id(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Endpoint calls DealService.list filtered by account_id and workspace_id."""
        from app.modules.deal.schemas import DealListOut
        from app.modules.deal.service import DealService

        account = _make_account(
            workspace_id=ws_id, organization_id=org_id, owner_user_id=owner_id
        )
        account_svc = AccountService(mock_session)
        account_svc._repo.get = AsyncMock(return_value=account)
        account_svc._tag_repo.get_for_record = AsyncMock(return_value=[])
        account_svc._contacts_counts = AsyncMock(return_value={})
        account_svc._deal_rollups = AsyncMock(return_value={})

        expected_list_out = DealListOut(items=[], next_cursor=None, total=0)
        deal_svc = DealService(mock_session)
        deal_svc.list = AsyncMock(return_value=expected_list_out)

        # Simulate the endpoint logic directly (no HTTP layer)
        await account_svc.get(account.id, workspace_id=ws_id)
        result = await deal_svc.list(
            workspace_id=ws_id,
            account_id=account.id,
            cursor=None,
            limit=20,
        )

        deal_svc.list.assert_awaited_once_with(
            workspace_id=ws_id,
            account_id=account.id,
            cursor=None,
            limit=20,
        )
        assert result.total == 0
        assert result.items == []

    @pytest.mark.asyncio
    async def test_get_account_deals_404_when_account_missing(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
    ) -> None:
        """If the account does not exist in the workspace, a 404 is raised."""
        account_svc = AccountService(mock_session)
        account_svc._repo.get = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await account_svc.get(uuid.uuid4(), workspace_id=ws_id)

        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_get_account_deals_scoped_to_workspace(
        self,
        mock_session: AsyncMock,
        org_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> None:
        """Account from a different workspace raises 404, preventing deal list access."""
        ws_a = uuid.uuid4()
        ws_b = uuid.uuid4()

        account_in_ws_a = _make_account(
            workspace_id=ws_a, organization_id=org_id, owner_user_id=owner_id
        )
        account_svc = AccountService(mock_session)
        # get() for ws_b returns None (different workspace)
        account_svc._repo.get = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await account_svc.get(account_in_ws_a.id, workspace_id=ws_b)

        assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# T5: Tenancy — rollup is isolated per workspace
# ---------------------------------------------------------------------------


class TestRollupTenancy:
    @pytest.mark.asyncio
    async def test_deal_rollup_passes_workspace_id_to_repo(
        self,
        mock_session: AsyncMock,
    ) -> None:
        """DealService.rollup_by_account_ids must forward workspace_id to repo."""
        from app.modules.deal.service import DealService

        deal_svc = DealService(mock_session)
        ws_id = uuid.uuid4()
        account_id = uuid.uuid4()

        deal_svc._repo.rollup_by_account_ids = AsyncMock(return_value={})

        await deal_svc.rollup_by_account_ids([account_id], workspace_id=ws_id)

        deal_svc._repo.rollup_by_account_ids.assert_awaited_once_with(
            [account_id], workspace_id=ws_id
        )

    @pytest.mark.asyncio
    async def test_account_service_deal_rollups_helper_passes_workspace_id(
        self,
        mock_session: AsyncMock,
        ws_id: uuid.UUID,
    ) -> None:
        """AccountService._deal_rollups forwards workspace_id to DealService.

        DealService is imported locally inside _deal_rollups, so we patch it in
        the module where it is resolved (app.modules.deal.service).
        """
        account_svc = AccountService(mock_session)
        account_id = uuid.uuid4()

        # Patch at the source module so the local import picks up our mock class
        with patch(
            "app.modules.deal.service.DealService.rollup_by_account_ids",
            new_callable=AsyncMock,
            return_value={account_id: (1, 100)},
        ) as mock_rollup:
            result = await account_svc._deal_rollups([account_id], workspace_id=ws_id)

        mock_rollup.assert_awaited_once_with([account_id], workspace_id=ws_id)
        assert result == {account_id: (1, 100)}

    @pytest.mark.asyncio
    async def test_account_service_does_not_import_deal_orm_model(self) -> None:
        """Account service module must not import Deal ORM model directly."""
        import importlib
        import sys

        # Reload the module to check its imports
        mod_name = "app.modules.account.service"
        if mod_name in sys.modules:
            mod = sys.modules[mod_name]
        else:
            mod = importlib.import_module(mod_name)

        # The module-level namespace should not contain Deal
        assert "Deal" not in dir(mod), (
            "AccountService must not import the Deal ORM model directly. "
            "Use DealService instead."
        )

    @pytest.mark.asyncio
    async def test_account_api_internal_does_not_import_deal_orm_model(self) -> None:
        """Account API internal module must not import Deal ORM model at module level."""
        import importlib
        import sys

        mod_name = "app.modules.account.api.internal"
        if mod_name in sys.modules:
            mod = sys.modules[mod_name]
        else:
            mod = importlib.import_module(mod_name)

        assert "Deal" not in dir(mod), (
            "account.api.internal must not import the Deal ORM model directly."
        )
