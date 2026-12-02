"""share question ids across pre-version interview guides

Revision ID: f0d3732761e4
Revises: 839dda51545a
Create Date: 2026-12-02 10:06:42.782222

"""

# NOTE: Don't manage the touch-last_updated triggers here. alembic/env.py
# uninstalls them before every run and reinstalls the full set from
# app/db/triggers.py after, so batch_alter_table on `project`, `testrun` etc.
# cannot lose or break them.
import json
import uuid
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

import app.db.types  # noqa: F401

# revision identifiers, used by Alembic.
revision: str = "f0d3732761e4"
down_revision: str | None = "839dda51545a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# An interview keeps its own rendered copy of the guide
# (`interview.interview_guide`), and its messages place themselves in it by
# position. A question's id is what says which of the project's questions a
# position was -- across a shuffle, and across versions that moved it -- so it
# is what the survey responses export keys its columns by.
#
# Interviews started before content versions existed (`content_version_id`
# NULL) have ids that name nothing: the per-language guides they were rendered
# from stored none, so every copy was given new random ones. On the dev copy of
# production that was all 1,390 of them, and an export gave each respondent a
# column of their own. Each of their questions is given the id of the
# project's question it was instead:
#
# 1. The question in the project's draft or any of its versions whose wording
#    (main question or an alternative wording) is the copy's, in the
#    interview's language, else in any language. Only a match to exactly one
#    question counts. That was 92% of them.
# 2. Otherwise -- the wording changed before versions kept a record of it --
#    an id made from the project and the wording (`uuid5`), so every
#    respondent asked the same old wording shares one column, and running this
#    again makes the same ids.
#
# Every occurrence of an old id in the copy is replaced, so a condition naming
# the question still names it. Two questions of one copy are never given the
# same id: the second keeps its own. Interviews with a content version are
# left alone; their ids are the project's already.
#
# Deliberately plain JSON, not the lib's models: this must keep doing the same
# thing however the models change later. Idempotent: an id the project's
# guides know is kept, and step 2 is deterministic.
#
# Sections are reconciled too, through their matched questions or a unique
# localized description. Ambiguous or unresolvable sections keep their ids.
# This must precede b160338eee25 copying guide ids onto messages and chunks.
#
# Downgrade changes nothing: the ids replaced were random and named nothing.

NAMESPACE = uuid.UUID("5b0f6f1e-3c2a-4f61-9d0e-6a4f0c9d2b17")

content = sa.table(
    "projectcontent", sa.column("project_id"), sa.column("guide", sa.JSON())
)
version = sa.table(
    "projectcontentversion", sa.column("project_id"), sa.column("guide", sa.JSON())
)
interview = sa.table(
    "interview",
    sa.column("id"),
    sa.column("project_id"),
    sa.column("language", sa.Text()),
    sa.column("content_version_id"),
    sa.column("interview_guide", sa.JSON()),
)

Json = Any


def _load(raw: Json) -> Json:
    # JSON columns come back as text on some drivers.
    return json.loads(raw) if isinstance(raw, str) else raw


def _norm(text: Any) -> str:
    return " ".join(text.split()).casefold() if isinstance(text, str) else ""


def _sections(guide: Json) -> list[Json]:
    if not isinstance(guide, dict):
        return []
    return [s for s in guide.get("question_sections") or [] if isinstance(s, dict)]


def _questions(guide: Json) -> list[Json]:
    if not isinstance(guide, dict):
        return []
    return [
        question
        for section in guide.get("question_sections") or []
        if isinstance(section, dict)
        for question in section.get("questions") or []
        if isinstance(question, dict)
    ]


class _Known:
    """A project's questions, by wording: every id its draft and versions
    give each wording, per language and in any language."""

    def __init__(self) -> None:
        self.ids: set[str] = set()
        self.section_ids: set[str] = set()
        self.sections_by_question: dict[str, set[str]] = defaultdict(set)
        self.sections_by_language: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.sections_by_text: dict[str, set[str]] = defaultdict(set)
        self.by_language: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.by_text: dict[str, set[str]] = defaultdict(set)

    def add(self, guide: Json) -> None:
        for section in _sections(guide):
            section_id = section.get("id")
            if not isinstance(section_id, str):
                continue
            self.section_ids.add(section_id)
            for question in section.get("questions") or []:
                if isinstance(question, dict) and isinstance(question.get("id"), str):
                    self.sections_by_question[question["id"]].add(section_id)
            description = section.get("description")
            if isinstance(description, dict):
                for language, text in description.items():
                    if normalized := _norm(text):
                        self.sections_by_language[(language, normalized)].add(
                            section_id
                        )
                        self.sections_by_text[normalized].add(section_id)
        for question in _questions(guide):
            question_id = question.get("id")
            if not isinstance(question_id, str):
                continue
            self.ids.add(question_id)
            wordings = [question.get("main_question")]
            wordings += question.get("alternative_main_questions") or []
            for wording in wordings:
                if not isinstance(wording, dict):
                    continue
                for language, text in wording.items():
                    if _norm(text):
                        self.by_language[(language, _norm(text))].add(question_id)
                        self.by_text[_norm(text)].add(question_id)

    def match(self, language: str, text: str) -> str | None:
        for found in (self.by_language.get((language, text)), self.by_text.get(text)):
            if found and len(found) == 1:
                return next(iter(found))
        return None


def _replace(value: Json, ids: dict[str, str]) -> Json:
    """`value` with every string (key or value) that is an old id replaced."""
    if isinstance(value, str):
        return ids.get(value, value)
    if isinstance(value, list):
        return [_replace(item, ids) for item in value]
    if isinstance(value, dict):
        return {ids.get(k, k): _replace(v, ids) for k, v in value.items()}
    return value


def _new_ids(guide: Json, project_id: Any, language: str, known: _Known) -> dict:
    """Old id -> the project's id, for each question of one interview's copy."""
    ids: dict[str, str] = {}
    taken: set[str] = set()
    for question in _questions(guide):
        old = question.get("id")
        if not isinstance(old, str):
            continue
        new = old
        if old not in known.ids:
            text = _norm(question.get("main_question"))
            new = known.match(language, text) if text else None
            if new is None:
                new = (
                    str(uuid.uuid5(NAMESPACE, f"{uuid.UUID(str(project_id))}:{text}"))
                    if text
                    else old
                )
        if new in taken:
            new = old
        taken.add(new)
        if new != old:
            ids[old] = new
    # Resolve sections through the questions they contain, after those have
    # been reconciled. Never infer identity from a section's position: old
    # interview copies may have been shuffled. Conflicting evidence stays put.
    taken_sections = {
        section.get("id")
        for section in _sections(guide)
        if section.get("id") in known.section_ids
    }
    for section in _sections(guide):
        old = section.get("id")
        if not isinstance(old, str) or old in known.section_ids:
            continue
        candidates: set[str] = set()
        for question in section.get("questions") or []:
            if isinstance(question, dict):
                question_id = question.get("id")
                candidates.update(
                    known.sections_by_question.get(
                        ids.get(question_id, question_id), ()
                    )
                )
        if not candidates:
            text = _norm(section.get("description"))
            if text:
                candidates = known.sections_by_language.get((language, text), set())
                if not candidates:
                    candidates = known.sections_by_text.get(text, set())
        if len(candidates) == 1:
            new = next(iter(candidates))
            if new not in taken_sections:
                ids[old] = new
                taken_sections.add(new)
    return ids


def upgrade() -> None:
    bind = op.get_bind()

    known: dict[str, _Known] = defaultdict(_Known)
    for table in (content, version):
        for row in bind.execute(sa.select(table.c.project_id, table.c.guide)):
            known[str(row.project_id)].add(_load(row.guide))

    targets = bind.execute(
        sa.select(interview.c.id, interview.c.project_id, interview.c.language).where(
            interview.c.content_version_id.is_(None)
        )
    ).all()
    for target in targets:
        guide = _load(
            bind.execute(
                sa.select(interview.c.interview_guide).where(
                    interview.c.id == target.id
                )
            ).scalar_one()
        )
        ids = _new_ids(
            guide,
            target.project_id,
            target.language or "",
            known[str(target.project_id)],
        )
        if ids:
            bind.execute(
                interview.update()
                .where(interview.c.id == target.id)
                .values(interview_guide=_replace(guide, ids))
            )


def downgrade() -> None:
    pass
