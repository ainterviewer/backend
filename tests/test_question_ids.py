"""Each message's and chunk's section and question id.

A row's `(section, main_question)` is a place in its interview's own copy of
the guide; the ids at that place are what rows of different interviews are
compared by. The interview names them with each message, and a chunk copies
them from the messages it was built from.
"""

import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from ainterviewer.interfaces import EmbeddingChunk
from ainterviewer.interview_guides import InterviewGuide, Question, QuestionSection
from ainterviewer.types import EmbeddingKind, MessageRole
from app.db.repositories.embedding import EmbeddingRepository, PendingEmbedding
from app.db.repositories.interview import InterviewRepository
from app.db.tables import EmbeddingTable, InterviewTable, MessageTable
from app.types import InterviewType
from tests.helpers import create_schema

PROJECT = uuid.uuid4()

GUIDE = InterviewGuide(
    question_sections=[
        QuestionSection(
            description="One",
            questions=[Question(main_question="a"), Question(main_question="b")],
        ),
    ]
)
SECTION = GUIDE.question_sections[0].id
A, B = (q.id for q in GUIDE.question_sections[0].questions)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    create_schema(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def interview(session) -> InterviewTable:
    interview = InterviewTable(
        id=uuid.uuid4(),
        project_id=PROJECT,
        interview_guide=GUIDE,
        type=InterviewType.DISTRIBUTED,
    )
    session.add(interview)
    session.flush()
    return interview


def _insert(session, interview, n, role, main_question, **ids):
    InterviewRepository(session).insert_message(
        message_id=n,
        content="text",
        role=role,
        interview_id=interview.id,
        project_id=PROJECT,
        section=0,
        main_question=main_question,
        sub_question=0,
        **ids,
    )


def test_insert_message_stores_the_ids_the_interview_names(session, interview):
    _insert(
        session,
        interview,
        1,
        MessageRole.ASSISTANT,
        1,
        section_id=SECTION,
        question_id=B,
    )
    stored = session.execute(
        select(MessageTable.section_id, MessageTable.question_id)
    ).one()
    assert tuple(stored) == (SECTION, B)


def _chunk(interview, kind, section=None, main_question=None, message_id=None):
    return PendingEmbedding(
        chunk=EmbeddingChunk(
            kind=kind,
            text=f"{kind} {section} {main_question}",
            project_id=PROJECT,
            interview_id=interview.id,
            message_id=message_id,
            section=section,
            main_question=main_question,
        ),
        text="t",
        vector=[1.0],
    )


def test_a_chunk_copies_the_ids_of_the_messages_it_covers(session, interview):
    _insert(
        session,
        interview,
        1,
        MessageRole.ASSISTANT,
        1,
        section_id=SECTION,
        question_id=B,
    )
    _insert(
        session, interview, 2, MessageRole.USER, 1, section_id=SECTION, question_id=B
    )

    EmbeddingRepository(session).store(
        [
            _chunk(interview, EmbeddingKind.MESSAGE, 0, 1, message_id=2),
            _chunk(interview, EmbeddingKind.QA_PAIR, 0, 1),
            _chunk(interview, EmbeddingKind.SECTION, 0),
            _chunk(interview, EmbeddingKind.INTERVIEW),
        ],
        model="m",
    )

    stored = {
        row.kind: (row.section_id, row.question_id)
        for row in session.execute(select(EmbeddingTable)).scalars()
    }
    assert stored == {
        EmbeddingKind.MESSAGE: (SECTION, B),
        EmbeddingKind.QA_PAIR: (SECTION, B),
        EmbeddingKind.SECTION: (SECTION, None),
        EmbeddingKind.INTERVIEW: (None, None),
    }
