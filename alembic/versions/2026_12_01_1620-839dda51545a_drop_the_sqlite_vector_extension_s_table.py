"""drop the sqlite-vector extension's table

The extension created `_sqliteai_vector` on the first connection to every
database, to hold what `vector_init` registers. Nothing ever called
`vector_init` -- embedding search is an exact NumPy scan -- so the table is
empty, and with the extension gone nothing owns it.

Revision ID: 839dda51545a
Revises: a3d6f19c0e42
Create Date: 2026-12-01 16:20:00.697024

"""

# NOTE: Don't manage the touch-last_updated triggers here. alembic/env.py
# uninstalls them before every run and reinstalls the full set from
# app/db/triggers.py after, so batch_alter_table on `project`, `testrun` etc.
# cannot lose or break them.
from collections.abc import Sequence

import sqlalchemy as sa  # noqa: F401
from alembic import op

import app.db.types  # noqa: F401

# revision identifiers, used by Alembic.
revision: str = "839dda51545a"
down_revision: str | None = "a3d6f19c0e42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS _sqliteai_vector")


def downgrade() -> None:
    # Nothing to restore: the table was empty and only the extension used it.
    pass
