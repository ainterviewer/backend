"""ranking items take min_entries and max_entries

Revision ID: 8c3ffd5abf91
Revises: b160338eee25
Create Date: 2026-12-03 12:00:00

"""

# NOTE: Don't manage the touch-last_updated triggers here. alembic/env.py
# uninstalls them before every run and reinstalls the full set from
# app/db/triggers.py after, so batch_alter_table on `project`, `testrun` etc.
# cannot lose or break them.
import json
from collections.abc import Callable, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from pycrdt import Doc, Map

import app.db.types  # noqa: F401

# revision identifiers, used by Alembic.
revision: str = "8c3ffd5abf91"
down_revision: str | None = "b160338eee25"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# A ranking item ranked exactly `top_n` of its options (unset, all of them); it
# now ranks between `min_entries` and `max_entries`, the bounds a list item
# has (ainterviewer `feat(survey): rank between a fewest and a most number of
# options`). A ranking's unset `min_entries` means as many as `max_entries`,
# so `top_n` is `max_entries` renamed: the same value asks the same of the
# respondent. The lib forbids unknown fields, so
# every stored copy is rewritten here:
#
# - `projectcontent.guide` and `projectcontentversion.guide`, the localized
#   guide. A rewritten version's `content_hash` is cleared: it only dedupes,
#   and NULL is what a version no new snapshot dedupes against.
# - `contentdoc.state` for the guide, a Yjs doc keeping each question's survey
#   item as a map of JSON-text values. Renamed in place rather than dropped
#   and re-seeded: the doc may hold edits that never reached the column.
# - `interview.interview_guide`, each interview's rendered copy.
# - `message.survey_item`, the item a question was asked with.
#
# Deliberately plain JSON, not the lib's models: this must keep doing the same
# thing however the models change later. Idempotent: an item with no `top_n`
# key is left as is.

content = sa.table(
    "projectcontent",
    sa.column("id"),
    sa.column("guide", sa.JSON()),
)
version = sa.table(
    "projectcontentversion",
    sa.column("id"),
    sa.column("guide", sa.JSON()),
    sa.column("content_hash", sa.Text()),
)
doc_table = sa.table(
    "contentdoc",
    sa.column("id"),
    sa.column("part", sa.Text()),
    sa.column("state", sa.LargeBinary()),
)
interview = sa.table(
    "interview",
    sa.column("id"),
    sa.column("interview_guide", sa.JSON()),
)
message = sa.table(
    "message",
    sa.column("id"),
    sa.column("survey_item", sa.JSON()),
)

Json = Any
# Rewrites one ranking item's dict in place; True if it changed it.
Rewrite = Callable[[dict], bool]


def _load(raw: Json) -> Json:
    # JSON columns come back as text on some drivers.
    return json.loads(raw) if isinstance(raw, str) else raw


def _is_ranking(item: Json) -> bool:
    return isinstance(item, dict) and item.get("type") == "ranking"


def _upgrade_item(item: dict) -> bool:
    if "top_n" not in item:
        return False
    item["max_entries"] = item.pop("top_n")
    item.setdefault("min_entries", None)
    return True


def _downgrade_item(item: dict, narrowed: list[int]) -> bool:
    """The older shape ranks exactly `top_n`: an item that let the respondent
    rank fewer is counted in `narrowed`."""
    if "max_entries" not in item and "min_entries" not in item:
        return False
    low, high = item.pop("min_entries", None), item.pop("max_entries", None)
    if low is not None and low != high:
        narrowed[0] += 1
    item["top_n"] = high
    return True


def _rewrite_guide(guide: Json, rewrite: Rewrite) -> bool:
    changed = False
    for section in (guide or {}).get("question_sections") or []:
        for question in section.get("questions") or []:
            item = question.get("survey_item")
            if _is_ranking(item) and rewrite(item):
                changed = True
    return changed


def _rewrite_column(bind, table, column: str, rewrite: Rewrite, **on_change) -> None:
    for row in bind.execute(sa.select(table.c.id, table.c[column])).all():
        guide = _load(row[1])
        if guide is not None and _rewrite_guide(guide, rewrite):
            bind.execute(
                table.update()
                .where(table.c.id == row.id)
                .values({column: guide, **on_change})
            )


def _rewrite_messages(bind, rewrite: Rewrite) -> None:
    for row in bind.execute(
        sa.select(message.c.id, message.c.survey_item).where(
            message.c.survey_item.is_not(None)
        )
    ).all():
        item = _load(row.survey_item)
        if _is_ranking(item) and rewrite(item):
            bind.execute(
                message.update().where(message.c.id == row.id).values(survey_item=item)
            )


def _rewrite_docs(bind, rewrite: Rewrite) -> None:
    """Rewrite each ranking item in every guide doc. Its values are JSON text,
    as `app.collab.guide_doc._set_value` writes them; `rewrite` is given and
    returns them decoded."""
    for row in bind.execute(
        sa.select(doc_table.c.id, doc_table.c.state).where(
            # An enum on Postgres, which a text parameter does not compare to.
            sa.cast(doc_table.c.part, sa.Text()) == "GUIDE"
        )
    ).all():
        doc = Doc()
        doc.apply_update(row.state)
        questions = doc.get("questions", type=Map)
        changed = False
        with doc.transaction():
            for entry in questions.values():
                if not isinstance(entry, Map):
                    continue
                item = entry.get("survey_item")
                if not isinstance(item, Map) or item.get("type") != '"ranking"':
                    continue
                keys = ("top_n", "min_entries", "max_entries")
                old = {key: json.loads(item[key]) for key in keys if key in item}
                new = dict(old, type="ranking")
                if not rewrite(new):
                    continue
                new.pop("type")
                for key in old.keys() - new.keys():
                    del item[key]
                for key, value in new.items():
                    item[key] = json.dumps(
                        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                    )
                changed = True
        if changed:
            bind.execute(
                doc_table.update()
                .where(doc_table.c.id == row.id)
                .values(state=doc.get_update())
            )


def _rewrite_all(bind, rewrite: Rewrite) -> None:
    _rewrite_column(bind, content, "guide", rewrite)
    _rewrite_docs(bind, rewrite)
    _rewrite_column(bind, version, "guide", rewrite, content_hash=None)
    _rewrite_column(bind, interview, "interview_guide", rewrite)
    _rewrite_messages(bind, rewrite)


def upgrade() -> None:
    _rewrite_all(op.get_bind(), _upgrade_item)


def downgrade() -> None:
    narrowed = [0]
    _rewrite_all(op.get_bind(), lambda item: _downgrade_item(item, narrowed))
    if narrowed[0]:
        print(
            f"[{revision}] {narrowed[0]} ranking item copies let the respondent "
            "rank fewer than their most; the older shape asks for exactly that many"
        )
