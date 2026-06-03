"""Startup/shutdown hooks and in-process event bus wiring."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.db.session import async_session_factory, engine
from app.modules.role.seed import seed_builtin_roles

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    try:
        async with async_session_factory() as session:
            await seed_builtin_roles(session)
    except Exception:
        logger.warning("Built-in role seed skipped (database unavailable)", exc_info=True)
    yield
    await engine.dispose()
