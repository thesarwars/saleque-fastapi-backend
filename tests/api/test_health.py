import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_healthz(client: AsyncClient) -> None:
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_version(client: AsyncClient) -> None:
    response = await client.get("/version")
    assert response.status_code == 200
    data = response.json()
    assert "git_sha" in data
    assert "build_time" in data


@pytest.mark.asyncio
@pytest.mark.integration
async def test_readyz_without_services(client: AsyncClient) -> None:
    response = await client.get("/readyz")
    assert response.status_code == 503
