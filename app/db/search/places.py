"""Where a message or chunk sits in the project's current guide.

Rows say where they are by position, ``(section, main_question)``, a place in
their interview's own copy of the guide, which a shuffle reorders and an edit
between versions moves: the same position is a different question in
different interviews. Rows also carry the ids at that place
(`MessageTable.section_id` / `question_id`, named by the interview), and the ids
are what is the same everywhere. `Places` turns them into positions in the
*current* guide, which is what every position the dashboard sends or is sent
means: the filters it builds from the guide, the cards it labels from it.

A question or section the current guide no longer has is placed in one more
section after its last, so it never takes the place of one that is there.
Removed questions are numbered there in the order they were first asked in,
across the whole project, so the same question gets the same place in every
response whoever is being looked at. A row with no id (none is stored
without one since revision b160338eee25, but a position past the end of its
interview's guide has none) keeps its own position.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.types import MessageRole

from ..tables import MessageTable

#: How the section holding what the guide no longer has is described.
NO_LONGER_IN_THE_GUIDE = "No longer in the guide"

#: A place in the interview guide: zero-based ``(section, main_question)``.
Coordinate = tuple[int, int]

#: What identifies a question across interviews: its id, or where a row
#: records none, the place it was asked at.
QuestionKey = UUID | Coordinate


def removed_section(guide: InterviewGuide | None) -> int:
    """The section questions no longer in the guide are placed in."""
    return 0 if guide is None else len(guide.question_sections)


@dataclass(frozen=True)
class Places:
    """Current-guide places for a project's questions and sections."""

    questions: Mapping[QuestionKey, Coordinate]
    sections: Mapping[UUID, int]
    removed_section: int

    def question(
        self, question_id: UUID | None, section: int, main_question: int
    ) -> Coordinate:
        """Where the question asked at ``(section, main_question)`` of some
        interview, with this id there, stands now."""
        key: QuestionKey = question_id or (section, main_question)
        # A question not among what the project was seen asking can only be
        # one written since the places were read; it keeps its own place.
        return self.questions.get(key, (section, main_question))

    def section(self, section_id: UUID | None, section: int) -> int:
        if section_id is None:
            return section
        return self.sections.get(section_id, self.removed_section)

    def place(
        self,
        section_id: UUID | None,
        question_id: UUID | None,
        section: int | None,
        main_question: int | None,
    ) -> tuple[int | None, int | None]:
        """A row's ``(section, main_question)``, placed: by its question where
        it has one, by its section where it has only that."""
        if section is None:
            return None, None
        if main_question is None:
            return self.section(section_id, section), None
        return self.question(question_id, section, main_question)

    def question_ids(self, coordinates: Iterable[Coordinate]) -> set[UUID]:
        """The ids of the questions at these current-guide places: what a
        filter built from the guide selects rows by."""
        wanted = set(coordinates)
        return {
            key
            for key, place in self.questions.items()
            if isinstance(key, UUID) and place in wanted
        }

    def section_ids(self, sections: Iterable[int]) -> set[UUID]:
        wanted = set(sections)
        return {key for key, place in self.sections.items() if place in wanted}


def guide_places(
    guide: InterviewGuide | None,
    asked: Iterable[tuple[QuestionKey, Coordinate]] = (),
) -> Places:
    """The places of `guide`'s questions and sections, and of those `asked`
    names that it no longer has.

    `asked` is questions by key, each with a place it was asked at; a removed
    one is numbered by the first. One with no id is placed where it was asked.
    """
    questions: dict[QuestionKey, Coordinate] = {}
    sections: dict[UUID, int] = {}
    if guide is not None:
        for s, section in enumerate(guide.question_sections):
            sections[section.id] = s
            for q, question in enumerate(section.questions):
                questions[question.id] = (s, q)

    first_asked: dict[QuestionKey, Coordinate] = {}
    for key, coordinate in asked:
        if isinstance(key, tuple):
            questions.setdefault(key, key)
        elif key not in questions:
            first_asked[key] = min(first_asked.get(key, coordinate), coordinate)

    trailing = removed_section(guide)
    removed = sorted(first_asked, key=lambda key: (first_asked[key], str(key)))
    for n, key in enumerate(removed):
        questions[key] = (trailing, n)
    return Places(questions, sections, trailing)


def project_places(
    session: Session, project_id: UUID, guide: InterviewGuide | None
) -> Places:
    """`guide_places` over every main question the project's interviews
    asked, of every type: the same places for every reader of the project.

    One scan of the project's interviewer messages, for the distinct places
    each question was asked at.
    """
    rows = session.execute(
        select(
            MessageTable.question_id, MessageTable.section, MessageTable.main_question
        )
        .distinct()
        .where(
            MessageTable.project_id == project_id,
            MessageTable.role == MessageRole.ASSISTANT,
            MessageTable.section.is_not(None),
            MessageTable.main_question.is_not(None),
            func.coalesce(MessageTable.sub_question, 0) == 0,
            MessageTable.question_id.is_not(None),
        )
    ).all()
    return guide_places(
        guide, ((row.question_id, (row.section, row.main_question)) for row in rows)
    )
