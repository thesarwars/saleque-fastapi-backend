"""Migration tests for EPIC-28 (STORY-080) migration 040 — widen
``ck_attachment_links_parent_kind`` to add ``mail_message``.

Verifies:
  - The 040 -> 039 -> 040 upgrade/downgrade cycle runs clean.
  - After upgrade (head), the CHECK constraint accepts all six parent kinds.
  - After downgrade (-1), the CHECK constraint is back to the original five
    (mail_message removed) — round-tripped back to head at the end.
  - The ORM model's ``CheckConstraint`` text matches the migration's
    six-value list exactly (parity — see app/modules/attachment/models.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from app.modules.attachment.models import AttachmentLink
from sqlalchemy import CheckConstraint, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_ALEMBIC_INI = Path(__file__).resolve().parents[3] / "alembic.ini"

_CONSTRAINT = "ck_attachment_links_parent_kind"
_KINDS_FIVE = {"lead", "account", "deal", "task", "activity"}
_KINDS_SIX = _KINDS_FIVE | {"mail_message"}


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Fresh NullPool session — no RLS GUCs set, no bypass."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _constraint_kinds(session: AsyncSession) -> set[str]:
    """Extract the allowed value list out of the live CHECK constraint's definition.

    Postgres normalizes ``IN (...)`` into ``= ANY (ARRAY['lead'::text, ...])``
    when it renders ``pg_get_constraintdef`` — pull out the quoted string
    literals directly rather than assuming the original ``IN`` syntax.
    """
    result = await session.execute(
        text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = :name AND conrelid = 'attachment_links'::regclass "
            "AND contype = 'c'"
        ),
        {"name": _CONSTRAINT},
    )
    definition = result.scalar_one()
    return set(re.findall(r"'([^']*)'", definition))


async def _read_constraint_kinds() -> set[str]:
    async with _new_session() as session, session.begin():
        return await _constraint_kinds(session)


# ---------------------------------------------------------------------------
# Migration upgrade/downgrade cycle
# ---------------------------------------------------------------------------


def test_migration_040_upgrade_downgrade_cycle_is_clean() -> None:
    """040 -> 039 -> 040 must run without error and leave the DB at head."""
    cfg = Config(str(_ALEMBIC_INI))
    try:
        command.downgrade(cfg, "-1")
    finally:
        command.upgrade(cfg, "head")


@pytest.mark.integration
def test_constraint_has_six_kinds_after_upgrade_and_five_after_downgrade() -> None:
    """Round-trips the constraint itself and checks the value list at each state.

    NOT an ``async def`` test: ``alembic.command.downgrade``/``upgrade`` each
    spin their own ``asyncio.run()`` internally (see ``alembic/env.py``),
    which raises "cannot be called from a running event loop" if this
    function is itself scheduled on pytest-asyncio's loop. Each async DB
    check below runs via its own ``asyncio.run()`` instead, sequentially,
    with no loop nesting — mirrors the sync
    ``test_migration_040_upgrade_downgrade_cycle_is_clean`` above.
    """
    cfg = Config(str(_ALEMBIC_INI))
    try:
        kinds = asyncio.run(_read_constraint_kinds())
        assert kinds == _KINDS_SIX, (
            f"Expected {_CONSTRAINT} to allow {sorted(_KINDS_SIX)} at head, got "
            f"{sorted(kinds)}. See migration 040_attachment_mail_message."
        )

        command.downgrade(cfg, "-1")
        kinds = asyncio.run(_read_constraint_kinds())
        assert kinds == _KINDS_FIVE, (
            f"Expected {_CONSTRAINT} to allow only {sorted(_KINDS_FIVE)} after "
            f"downgrading past 040, got {sorted(kinds)}."
        )
    finally:
        command.upgrade(cfg, "head")

    kinds = asyncio.run(_read_constraint_kinds())
    assert kinds == _KINDS_SIX, (
        "DB must be left at head (six kinds) after this test — got "
        f"{sorted(kinds)}."
    )


# ---------------------------------------------------------------------------
# ORM <-> migration parity
# ---------------------------------------------------------------------------


def test_orm_model_check_constraint_matches_migration_six_kinds() -> None:
    """AttachmentLink's declared CheckConstraint must carry the same six values
    as migration 040 (no drift between the ORM model and the applied schema)."""
    constraints = [
        c for c in AttachmentLink.__table__.constraints if isinstance(c, CheckConstraint)
    ]
    matches = [c for c in constraints if c.name == _CONSTRAINT]
    assert len(matches) == 1, f"Expected exactly one {_CONSTRAINT} CheckConstraint on the model"

    sqltext = str(matches[0].sqltext)
    inner = sqltext.split("(", 1)[1].rsplit(")", 1)[0]
    kinds = {token.strip().strip("'") for token in inner.split(",")}
    assert kinds == _KINDS_SIX, (
        f"ORM model CheckConstraint carries {sorted(kinds)}, expected "
        f"{sorted(_KINDS_SIX)} to match migration 040_attachment_mail_message."
    )
