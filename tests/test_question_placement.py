"""Answers are placed in the current guide by question id, not by the position
a message carries.

A message's `(section, main_question)` is a place in its own interview's copy
of the guide, which a shuffle reorders and an edit between versions moves. The
report, the explore view's survey filter and its facets all read answers by
coordinate; these pin that a coordinate is one question for every interview.
"""

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import (
    InterviewGuide,
    LocalizedInterviewGuide,
    Question,
    QuestionSection,
)
from ainterviewer.interview_guides.survey_items import RadioItem
from ainterviewer.types import MessageRole
from app.api.dashboard.analysis.embeddings import survey_facets
from app.api.dashboard.analysis.report import get_project_item_distributions
from app.db.crud import InterviewDataBase
from app.db.repositories.project import render_default_guide
from app.db.search.places import NO_LONGER_IN_THE_GUIDE, guide_places
from app.db.search.survey_answers import (
    OptionValue,
    SurveyFilter,
    answer_rows,
    matching_interviews,
)
from app.db.sqlite.regexp import register_regexp
from app.db.tables import Base, InterviewTable, MessageTable, ProjectContentTable
from app.schemas.monitoring import ItemDistributionParams
from app.types import InterviewType

PROJECT = uuid.uuid4()

GENDER = RadioItem(options=["Female", "Male"])
TRANSPORT = RadioItem(options=["Bike", "Bus"])
PET = RadioItem(options=["Cat", "Dog"])


def _question(prompt, item) -> Question:
    return Question(main_question=prompt, survey_item=item)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    register_regexp(engine)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            ProjectContentTable(
                project_id=PROJECT,
                languages=["EN"],
                default_language="EN",
                guide=LocalizedInterviewGuide.from_rendered(
                    {
                        "EN": InterviewGuide(
                            question_sections=[
                                QuestionSection(
                                    description="About you",
                                    questions=[
                                        _question("What is your gender?", GENDER),
                                        _question("How do you travel?", TRANSPORT),
                                    ],
                                )
                            ]
                        )
                    },
                    "EN",
                ),
            )
        )
        session.flush()
        yield session


def _current(session) -> InterviewGuide:
    guide = render_default_guide(session, PROJECT)
    assert guide is not None
    return guide


def _interview(session, guide: InterviewGuide, answers: list[str]) -> uuid.UUID:
    """An interview that ran `guide`, answering its questions in order."""
    interview = InterviewTable(
        id=uuid.uuid4(),
        project_id=PROJECT,
        interview_guide=guide,
        type=InterviewType.DISTRIBUTED,
    )
    session.add(interview)
    position = 0
    for q, (question, answer) in enumerate(
        zip(guide.question_sections[0].questions, answers, strict=True)
    ):
        for role, content, item in [
            (MessageRole.ASSISTANT, question.main_question, question.survey_item),
            (MessageRole.USER, answer, None),
        ]:
            position += 1
            session.add(
                MessageTable(
                    id=uuid.uuid4(),
                    message_id=position,
                    interview_id=interview.id,
                    project_id=PROJECT,
                    role=role,
                    content=content,
                    section=0,
                    main_question=q,
                    # As the interview stores them.
                    section_id=guide.question_sections[0].id,
                    question_id=question.id,
                    sub_question=0,
                    survey_item=item,
                )
            )
    session.flush()
    return interview.id


def _shuffled(session) -> InterviewGuide:
    """The current guide as a shuffle put it: travel first, gender second."""
    copy = _current(session).model_copy(deep=True)
    questions = copy.question_sections[0].questions
    questions.reverse()
    return copy


def _with_removed(session) -> InterviewGuide:
    """An older version: gender, then a pet question since removed."""
    copy = _current(session).model_copy(deep=True)
    copy.question_sections[0].questions[1] = _question("Cat or dog?", PET)
    return copy


def test_guide_places():
    gender, travel = (_question("g", GENDER), _question("t", TRANSPORT))
    guide = InterviewGuide(
        question_sections=[QuestionSection(description="", questions=[gender, travel])]
    )
    old, older = uuid.uuid4(), uuid.uuid4()
    places = guide_places(
        guide,
        [
            (travel.id, (0, 0)),
            (old, (0, 3)),
            (older, (0, 1)),
            # No id recorded: placed where it was asked.
            ((2, 5), (2, 5)),
        ],
    )
    assert places.question(gender.id, 9, 9) == (0, 0)
    assert places.question(travel.id, 0, 0) == (0, 1)
    # After the guide's one section, in the order they were asked.
    assert places.question(older, 0, 1) == (1, 0)
    assert places.question(old, 0, 3) == (1, 1)
    # No id: where it was asked.
    assert places.question(None, 2, 5) == (2, 5)
    assert places.question_ids([(0, 1), (1, 1)]) == {travel.id, old}


def test_a_shuffled_interview_is_filtered_by_the_question_it_answered(session):
    in_order = _interview(session, _current(session), ["Male", "Bike"])
    shuffled = _interview(session, _shuffled(session), ["Bus", "Male"])

    men = SurveyFilter(values={(0, 0): (OptionValue(1),)}, ranges={})
    assert matching_interviews(session, PROJECT, _current(session), men) == {
        in_order,
        shuffled,
    }
    bus = SurveyFilter(values={(0, 1): (OptionValue(1),)}, ranges={})
    assert matching_interviews(session, PROJECT, _current(session), bus) == {shuffled}


def test_facets_count_a_shuffled_interview_under_its_question(session):
    _interview(session, _current(session), ["Male", "Bike"])
    _interview(session, _shuffled(session), ["Bus", "Male"])

    gender, travel = survey_facets(session, PROJECT, False).items
    assert (gender.section, gender.main_question) == (0, 0)
    assert gender.question == "What is your gender?"
    assert [value.count for value in gender.values] == [0, 2]
    assert [value.count for value in travel.values] == [1, 1]


def test_a_removed_question_is_placed_after_the_guide(session):
    _interview(session, _current(session), ["Male", "Bike"])
    _interview(session, _with_removed(session), ["Female", "Dog"])

    rows = answer_rows(session, PROJECT, _current(session))
    assert sorted((row.coordinate, row.content) for row in rows) == [
        ((0, 0), "Female"),
        ((0, 0), "Male"),
        ((0, 1), "Bike"),
        ((1, 0), "Dog"),
    ]


def test_the_report_counts_answers_under_their_question(session):
    _interview(session, _current(session), ["Male", "Bike"])
    _interview(session, _shuffled(session), ["Bus", "Male"])
    _interview(session, _with_removed(session), ["Female", "Dog"])

    report = get_project_item_distributions(
        PROJECT,
        InterviewDataBase(session),
        None,  # ty: ignore[invalid-argument-type]
        None,  # ty: ignore[invalid-argument-type]
        ItemDistributionParams(),
    )

    by_place = {(item.section, item.main_question): item for item in report.items}
    assert set(by_place) == {(0, 0), (0, 1), (1, 0)}
    gender, travel, pet = by_place[(0, 0)], by_place[(0, 1)], by_place[(1, 0)]
    assert (gender.n_asked, gender.n_answered) == (3, 3)
    assert [count.count for count in gender.counts][:2] == [1, 2]
    assert (travel.n_asked, [count.count for count in travel.counts][:2]) == (
        2,
        [1, 1],
    )
    assert pet.question == "Cat or dog?"
    assert pet.n_answered == 1
    assert report.sections[-1].section == 1
    assert report.sections[-1].description == NO_LONGER_IN_THE_GUIDE
