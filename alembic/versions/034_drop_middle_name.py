"""Drop middle_name from users and leads; names are now first_name/last_name.

Revision ID: 034_drop_middle_name
Revises: 033_epic15_billing
Create Date: 2026-07-08

The name split introduced in ``032_split_full_name`` kept an optional
``middle_name`` column on ``users`` and ``leads``. Product decision: names are
just ``first_name`` + ``last_name``.

``full_name`` stays the maintained (app-composed) source of truth and is left
untouched. Before dropping ``middle_name`` we re-derive ``last_name`` from
``full_name`` with the new two-part rule (first token -> first_name, the rest
-> last_name) so no name text is lost: any tokens that previously lived in
``middle_name`` are absorbed into ``last_name`` and ``compose_full_name`` still
round-trips the original ``full_name``. This matches
``app.core.name_utils.split_full_name``.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "034_drop_middle_name"
down_revision: str | None = "033_epic15_billing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# New two-part rule: first_name = first token, last_name = everything after it.
_UPGRADE_BACKFILL_SQL = """
UPDATE {table}
SET
    first_name = split_part(trimmed.name, ' ', 1),
    last_name = CASE
        WHEN trimmed.token_count <= 1 THEN ''
        ELSE substr(trimmed.name, strpos(trimmed.name, ' ') + 1)
    END
FROM (
    SELECT
        id,
        regexp_replace(btrim(full_name), '\\s+', ' ', 'g') AS name,
        array_length(regexp_split_to_array(btrim(full_name), '\\s+'), 1) AS token_count
    FROM {table}
) AS trimmed
WHERE {table}.id = trimmed.id
"""

# Reverse (downgrade) rule mirrors 032: 3+ tokens -> first + middle remainder +
# last; 1-2 tokens -> middle NULL.
_DOWNGRADE_BACKFILL_SQL = """
UPDATE {table}
SET
    first_name = split_part(trimmed.name, ' ', 1),
    last_name = CASE
        WHEN trimmed.token_count <= 1 THEN ''
        ELSE split_part(trimmed.name, ' ', trimmed.token_count)
    END,
    middle_name = CASE
        WHEN trimmed.token_count <= 2 THEN NULL
        ELSE array_to_string(
            (regexp_split_to_array(trimmed.name, '\\s+'))[2:trimmed.token_count - 1],
            ' '
        )
    END
FROM (
    SELECT
        id,
        regexp_replace(btrim(full_name), '\\s+', ' ', 'g') AS name,
        array_length(regexp_split_to_array(btrim(full_name), '\\s+'), 1) AS token_count
    FROM {table}
) AS trimmed
WHERE {table}.id = trimmed.id
"""

# users.middle_name was VARCHAR(255); leads.middle_name was TEXT (see 032).
_COLUMN_TYPE = {"users": sa.String(255), "leads": sa.Text()}


def upgrade() -> None:
    for table in ("users", "leads"):
        op.execute(_UPGRADE_BACKFILL_SQL.format(table=table))
        op.drop_column(table, "middle_name")


def downgrade() -> None:
    for table in ("users", "leads"):
        op.add_column(table, sa.Column("middle_name", _COLUMN_TYPE[table], nullable=True))
        op.execute(_DOWNGRADE_BACKFILL_SQL.format(table=table))
