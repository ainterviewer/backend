"""Where a question stands in the project's current guide.

Rows say where they were asked by position, ``(section, main_question)``, a
place in their interview's own copy of the guide, which a shuffle reorders and
an edit between versions moves: the same position is a different question in
different interviews. So rows of different interviews are compared by the ids
they also carry (`MessageTable.section_id` / `question_id`, named by the
interview), and a position only ever means a place in the *current* guide:
what the dashboard builds its filters from and labels its cards with.

`Places` is where the two meet, at the edges of the API and nowhere else: a
place a request names becomes a question (`key_at`, `selection`), and a
question a response sends becomes a place (`of`, `place`). Everything between
is keyed by question id.

A question or section the current guide no longer has is placed in one more
section after its last, so it never takes the place of one that is there.
Removed questions are numbered there in the order they were first asked in,
across the whole project, so the same question gets the same place in every
response whoever is being looked at. A row with no question id answers no
question of the guide (a position past the end of its interview's copy) and
has no place.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.types import MessageRole

from ..tables import MessageTable

#: How the section holding what the guide no longer has is described.
NO_LONGER_IN_THE_GUIDE = "No longer in the guide"

#: A place in the current guide: zero-based ``(section, main_question)``.
Coordinate = tuple[int, int]


def removed_section(guide: InterviewGuide | None) -> int:
    """The section questions no longer in the guide are placed in."""
    return 0 if guide is None else len(guide.question_sections)


@dataclass(frozen=True)
class QuestionSelection:
    """Questions picked by place in the current guide, as what rows carry: the
    ids of the questions, and of the sections they are in (what a section
    chunk, which has no question, is matched by)."""

    question_ids: frozenset[UUID]
    section_ids: frozenset[UUID]


@dataclass(frozen=True)
class Places:
    """Current-guide places for a project's questions and sections.

    A snapshot, read once per request (`ProjectRepository.places`), so rows
    read after it can name a question it has not seen: one the draft no
    longer has, asked for the first time since. `of` gives each such question
    a place of its own after every other, the first time it is asked for one,
    so that two of them never share a place in one response, and `key_at`
    finds them there. The next snapshot numbers them with the other removed
    questions.
    """

    questions: Mapping[UUID, Coordinate]
    sections: Mapping[UUID, int]
    removed_section: int
    #: The places `of` gave questions the snapshot has not seen.
    _late: dict[UUID, Coordinate] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def of(self, question_id: UUID) -> Coordinate:
        """Where a question stands in the current guide."""
        place = self.questions.get(question_id) or self._late.get(question_id)
        if place is None:
            # Past every place the snapshot holds: the removed questions take
            # `(removed_section, n)` for n below len(questions) at most.
            place = (self.removed_section, len(self.questions) + len(self._late))
            self._late[question_id] = place
        return place

    def place(
        self, section_id: UUID | None, question_id: UUID | None
    ) -> tuple[int | None, int | None]:
        """A row's ``(section, main_question)`` for a response: its question's
        place where it has one, its section's where it has only that."""
        if question_id is not None:
            return self.of(question_id)
        if section_id is not None:
            return self.sections.get(section_id, self.removed_section), None
        return None, None

    def key_at(self, coordinate: Coordinate) -> UUID | None:
        """The question at a place in the current guide (or among the removed
        ones after it), None where there is none."""
        key = self._at.get(coordinate)
        if key is None and self._late:
            key = next((k for k, p in self._late.items() if p == coordinate), None)
        return key

    def question_ids(self, coordinates: Iterable[Coordinate]) -> set[UUID]:
        """The questions at these places."""
        return {key for place in coordinates if (key := self.key_at(place))}

    def section_ids(self, sections: Iterable[int]) -> set[UUID]:
        wanted = set(sections)
        return {key for key, place in self.sections.items() if place in wanted}

    def selection(self, coordinates: Iterable[Coordinate]) -> QuestionSelection:
        """What a question filter picking these places selects rows by."""
        places = set(coordinates)
        return QuestionSelection(
            question_ids=frozenset(self.question_ids(places)),
            section_ids=frozenset(self.section_ids({s for s, _ in places})),
        )

    @cached_property
    def _at(self) -> dict[Coordinate, UUID]:
        # One question per place by construction (`guide_places`).
        return {place: key for key, place in self.questions.items()}


def guide_places(
    guide: InterviewGuide | None,
    asked: Iterable[tuple[UUID, Coordinate]] = (),
) -> Places:
    """The places of `guide`'s questions and sections, and of those `asked`
    names that it no longer has.

    `asked` is questions by id, each with a place it was asked at; a removed
    one is numbered by the first.
    """
    questions: dict[UUID, Coordinate] = {}
    sections: dict[UUID, int] = {}
    if guide is not None:
        for s, section in enumerate(guide.question_sections):
            sections[section.id] = s
            for q, question in enumerate(section.questions):
                questions[question.id] = (s, q)

    first_asked: dict[UUID, Coordinate] = {}
    for question_id, coordinate in asked:
        if question_id not in questions:
            first_asked[question_id] = min(
                first_asked.get(question_id, coordinate), coordinate
            )

    trailing = removed_section(guide)
    removed = sorted(first_asked, key=lambda key: (first_asked[key], str(key)))
    for n, question_id in enumerate(removed):
        questions[question_id] = (trailing, n)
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
