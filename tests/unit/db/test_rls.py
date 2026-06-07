from unittest.mock import AsyncMock

import pytest
from app.db.rls import RlsContext, apply_session_rls, get_rls_context, set_rls_bypass, set_tenant_context


@pytest.mark.asyncio
async def test_apply_session_rls_sets_bypass() -> None:
    session = AsyncMock()
    set_rls_bypass(True)

    await apply_session_rls(session)

    assert session.execute.await_count == 4


@pytest.mark.asyncio
async def test_apply_session_rls_sets_tenant_variables() -> None:
    import uuid

    session = AsyncMock()
    user_id = uuid.uuid7()
    org_id = uuid.uuid7()
    workspace_id = uuid.uuid7()
    set_tenant_context(
        user_id=user_id,
        organization_id=org_id,
        workspace_id=workspace_id,
    )

    await apply_session_rls(session)

    ctx = get_rls_context()
    assert ctx.user_id == user_id
    assert ctx.organization_id == org_id
    assert ctx.workspace_id == workspace_id
    assert ctx.bypass is False
