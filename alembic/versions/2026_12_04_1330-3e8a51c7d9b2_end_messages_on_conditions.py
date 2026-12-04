"""end messages on conditions

The guide's `alt_outro`, shown when any condition ended the interview, is gone.
Each end-interview condition now says what the respondent is shown last
(`ending`: the guide's outro, nothing, or its own `end_message`).

Every stored guide moves its own: the draft and every version
(`LocalizedInterviewGuide`, text per language) and every interview's copy
(`InterviewGuide`, one language). Where `alt_outro` had text, each
end-interview condition that still ends with the outro now ends with that
text as its message, which is what its respondents were shown. Then the key
goes. A draft that changed has its revisions bumped, as an ORM write would,
so an editor holding the old guide gets a conflict rather than saving it back.

Lossy downgrade: `alt_outro` takes the first condition message found, and
every condition loses `ending` and `end_message`; an ending with nothing
becomes the outro.

Revision ID: 3e8a51c7d9b2
Revises: 2b10a28eb4b6
Create Date: 2026-12-04 13:30:00.000000

"""

import json
import logging
from collections.abc import Iterator, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3e8a51c7d9b2"
down_revision: str | None = "2b10a28eb4b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

DRAFT = sa.table(
    "projectcontent",
    sa.column("id"),
    sa.column("guide", sa.JSON()),
    sa.column("revision", sa.Integer()),
    sa.column("guide_revision", sa.Integer()),
)
VERSION = sa.table(
    "projectcontentversion", sa.column("id"), sa.column("guide", sa.JSON())
)
INTERVIEW = sa.table(
    "interview", sa.column("id"), sa.column("interview_guide", sa.JSON())
)

#: Each table holding guides, and the column it holds them in.
GUIDES = ((DRAFT, "guide"), (VERSION, "guide"), (INTERVIEW, "interview_guide"))


def _loaded(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _has_text(value: Any) -> bool:
    """Text in one language (an interview's copy) or in any (a source)."""
    if isinstance(value, dict):
        return any(isinstance(text, str) and text.strip() for text in value.values())
    return isinstance(value, str) and bool(value.strip())


def _conditions(guide: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for section in guide.get("question_sections") or []:
        for question in section.get("questions") or []:
            yield from question.get("conditions") or []


def _rows(table: sa.TableClause, column: str) -> Sequence[Any]:
    return (
        op.get_bind()
        .execute(sa.select(table.c.id, table.c[column].label("guide")))
        .all()
    )


def _write(
    table: sa.TableClause, column: str, row_id: Any, guide: Any, bump: bool
) -> None:
    values: dict[str, Any] = {column: guide}
    if table is DRAFT and bump:
        values |= {
            "revision": table.c.revision + 1,
            "guide_revision": table.c.guide_revision + 1,
        }
    op.get_bind().execute(sa.update(table).where(table.c.id == row_id).values(values))


def upgrade() -> None:
    moved = 0
    for table, column in GUIDES:
        for row in _rows(table, column):
            guide = _loaded(row.guide)
            if not isinstance(guide, dict) or "alt_outro" not in guide:
                continue

            alt_outro = guide.pop("alt_outro")
            changed = False
            if _has_text(alt_outro):
                for condition in _conditions(guide):
                    if (
                        condition.get("action") == "end_interview"
                        and (condition.get("ending") or "outro") == "outro"
                    ):
                        condition["ending"] = "message"
                        condition["end_message"] = alt_outro
                        changed = True
            moved += changed

            _write(table, column, row.id, guide, bump=changed)

    logger.info("Moved alt_outro onto the end conditions of %d guide(s)", moved)


def downgrade() -> None:
    for table, column in GUIDES:
        for row in _rows(table, column):
            guide = _loaded(row.guide)
            if not isinstance(guide, dict):
                continue

            alt_outro = None
            for condition in _conditions(guide):
                message = condition.pop("end_message", None)
                if condition.pop("ending", None) == "message" and alt_outro is None:
                    alt_outro = message
            guide["alt_outro"] = alt_outro

            _write(table, column, row.id, guide, bump=table is DRAFT)
