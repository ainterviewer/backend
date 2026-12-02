"""store section and question ids on messages and chunks

Revision ID: b160338eee25
Revises: f0d3732761e4
Create Date: 2026-12-02 11:02:37.392750

"""

# NOTE: Don't manage the touch-last_updated triggers here. alembic/env.py
# uninstalls them before every run and reinstalls the full set from
# app/db/triggers.py after, so batch_alter_table on `project`, `testrun` etc.
# cannot lose or break them.
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import app.db.types  # noqa: F401

# revision identifiers, used by Alembic.
revision: str = "b160338eee25"
down_revision: str | None = "f0d3732761e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# `message` and `embedding` rows say where they are in the guide by position,
# `(section, main_question)`, a place in their interview's own copy of it,
# which a shuffle reorders and an edit between versions moves. Filtering,
# grouping or labelling rows of different interviews by it mixes questions
# up. `section_id` / `question_id` hold the ids at that place in that copy.
#
# From here on the interview names them with each message
# (`PersistenceProtocol.insert_message`) and a chunk copies them from its
# messages when it is stored. This fills them in for the rows already there,
# from each interview's own guide, in plain SQL so that it keeps doing the same
# thing whatever the models become. An id that is not a UUID stays NULL, as
# does any for a row with no section (or no question). Idempotent.

TABLES = ("message", "embedding")


def _hex(value: str) -> str:
    return f"CASE WHEN length({value}) = 36 THEN lower(replace({value}, '-', '')) END"


def _backfill(table: str) -> str:
    guide = (
        "(SELECT interview_guide FROM interview"
        f" WHERE interview.id = {table}.interview_id)"
    )
    section = f"json_extract({guide}, printf('$.question_sections[%d].id', section))"
    question = (
        f"json_extract({guide}, "
        "printf('$.question_sections[%d].questions[%d].id', section, main_question))"
    )
    return f"""
        UPDATE {table} SET
            section_id = {_hex(section)},
            question_id = CASE WHEN main_question IS NOT NULL
                THEN {_hex(question)} END
        WHERE section IS NOT NULL
    """


def upgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("section_id", sa.Uuid(), nullable=True))
            batch.add_column(sa.Column("question_id", sa.Uuid(), nullable=True))
            batch.create_index(f"ix_{table}_section_id", ["section_id"])
            batch.create_index(f"ix_{table}_question_id", ["question_id"])
        op.execute(_backfill(table))


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_index(f"ix_{table}_question_id")
            batch.drop_index(f"ix_{table}_section_id")
            batch.drop_column("question_id")
            batch.drop_column("section_id")
