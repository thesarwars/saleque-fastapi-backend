"""Split full_name into first_name/middle_name/last_name on users and leads.

Revision ID: 032_split_full_name
Revises: 031_csvio_job_name
Create Date: 2026-07-06

``users.full_name`` and ``leads.full_name`` stay as maintained (app-composed)
columns — every ~84 read site (analytics, search, activity, reports, CSV
export, deal/account cards, etc.) keeps working unchanged.  Only the WRITE
path changes: the app now collects first_name (required) / middle_name
(optional) / last_name (required) and composes full_name from them.

This migration adds the three columns, backfills them from the existing
full_name via the same split rule as ``app.core.name_utils.split_full_name``
(1 token -> first only, 2 tokens -> first+last, 3+ tokens -> first + middle
remainder + last), then makes first_name/last_name NOT NULL. middle_name
stays nullable. full_name is untouched (still NOT NULL, still maintained by
the app).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "032_split_full_name"
down_revision: str | None = "031_csvio_job_name"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Splits a whitespace-trimmed full_name into (first, middle, last):
#   1 token  -> first = token,               middle = NULL, last = ''
#   2 tokens -> first = token 1,              middle = NULL, last = token 2
#   3+ tokens-> first = token 1, middle = tokens 2..n-1, last = token n
_BACKFILL_SQL = """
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


# users.full_name is VARCHAR(255) (matches the existing model column style);
# leads.full_name is TEXT — the new columns mirror each table's style.
_COLUMN_TYPE = {"users": sa.String(255), "leads": sa.Text()}


def upgrade() -> None:
    for table in ("users", "leads"):
        col_type = _COLUMN_TYPE[table]
        op.add_column(table, sa.Column("first_name", col_type, nullable=True))
        op.add_column(table, sa.Column("middle_name", col_type, nullable=True))
        op.add_column(table, sa.Column("last_name", col_type, nullable=True))

        op.execute(_BACKFILL_SQL.format(table=table))
        # Belt-and-braces: guarantee first_name/last_name are never left NULL
        # (an empty/whitespace-only full_name already backfills to '' above).
        op.execute(f"UPDATE {table} SET first_name = '' WHERE first_name IS NULL")
        op.execute(f"UPDATE {table} SET last_name = '' WHERE last_name IS NULL")

        op.alter_column(table, "first_name", nullable=False)
        op.alter_column(table, "last_name", nullable=False)


def downgrade() -> None:
    for table in ("users", "leads"):
        op.drop_column(table, "last_name")
        op.drop_column(table, "middle_name")
        op.drop_column(table, "first_name")
