"""Run Alembic migrations (used on local/docker startup)."""

from __future__ import annotations

import asyncio
import logging

from alembic import command
from alembic.config import Config

logger = logging.getLogger(__name__)

_ALEMBIC_INI = "alembic.ini"


def _upgrade_head_sync() -> None:
    cfg = Config(_ALEMBIC_INI)
    command.upgrade(cfg, "head")


async def run_migrations() -> None:
    """Apply pending migrations up to head."""
    logger.info("Running database migrations")
    await asyncio.to_thread(_upgrade_head_sync)
    logger.info("Database migrations complete")
