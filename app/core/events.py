"""Startup/shutdown hooks and in-process event bus wiring."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import get_settings
from app.db.migrate import run_migrations
from app.db.rls import apply_session_rls, set_rls_bypass
from app.db.session import async_session_factory, engine
from app.modules.role.seed import seed_builtin_roles

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.app_env == "local":
        try:
            await run_migrations()
        except Exception:
            logger.exception("Database migrations failed")
            raise

    try:
        async with async_session_factory() as session:
            set_rls_bypass(True)
            await apply_session_rls(session)
            await seed_builtin_roles(session)
    except Exception:
        logger.warning("Built-in role seed skipped (database unavailable)", exc_info=True)

    # Start the realtime broadcaster (web process only).  Guarded by try/except
    # so environments without a reachable Redis (CI, unit-test suites) can still
    # boot the app without crashing the lifespan.
    from app.modules.realtime import broadcaster  # noqa: PLC0415

    try:
        await broadcaster.start()
    except Exception:
        logger.warning(
            "Realtime broadcaster not started (Redis unavailable?)", exc_info=True
        )

    yield

    # Stop the broadcaster before disposing the engine so any in-flight
    # dispatches complete cleanly.
    try:
        await broadcaster.stop()
    except Exception:
        logger.debug("Realtime broadcaster stop error", exc_info=True)

    await engine.dispose()
