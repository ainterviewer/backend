"""Tests for the record of what respondents do while answering: pasting,
dropping and copying text, and leaving the page.

Scoped like a respondent's report (`test_message_reports.py`): the endpoint
takes the interview from the interview token, and the repository looks the
question up inside it, so an id from another interview is not found.
"""

import datetime
import io
import uuid

import polars as pl
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, delete, select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.types import MessageRole
from app.db.repositories.interview import InterviewRepository
from app.db.sqlite import register_sqlite
from app.db.tables import (
    AnswerInputEventTable,
    InterviewTable,
    MessageTable,
    ProjectFolderTable,
    ProjectTable,
    UserTable,
)
from app.db.utils import fix_nested_columns, messages_to_dataframe, write_messages_xlsx
from app.schemas.interviews import (
    AnswerInputEventCreate,
    AnswerInputEventPublic,
    MessagePublic,
)
from app.types import AnswerInputEventKind, InterviewType
from tests.helpers import create_schema

FOLDER = uuid.uuid4()
PROJECT = uuid.uuid4()
OURS = uuid.uuid4()
THEIRS = uuid.uuid4()


@pytest.fixture
def session():
    """One project with two interviews, each holding question 1."""
    engine = create_engine("sqlite://")
    register_sqlite(engine)
    create_schema(engine)
    with Session(engine) as session:
        owner = UserTable(
            id=uuid.uuid4(), email="ada@example.org", password="x", first_name="Ada"
        )
        session.add(owner)
        session.add(ProjectFolderTable(id=FOLDER, title="Folder"))
        session.add(
            ProjectTable(id=PROJECT, folder_id=FOLDER, title="P", owner_id=owner.id)
        )
        for interview_id in (OURS, THEIRS):
            session.add(
                InterviewTable(
                    id=interview_id,
                    project_id=PROJECT,
                    interview_guide=InterviewGuide(),
                    type=InterviewType.DISTRIBUTED,
                )
            )
            session.add(
                MessageTable(
                    id=uuid.uuid4(),
                    message_id=1,
                    interview_id=interview_id,
                    project_id=PROJECT,
                    role=MessageRole.ASSISTANT,
                    content="What do you think of the new bus routes?",
                )
            )
        session.commit()
        yield session


def record(session, interview_id=OURS, message_id=1, **event):
    event = {"kind": AnswerInputEventKind.PASTE, "length": 120, **event}
    return InterviewRepository(session).create_input_event(
        interview_id=interview_id,
        project_id=PROJECT,
        event=AnswerInputEventCreate(message_id=message_id, **event),
    )


def test_an_event_lands_on_the_question_of_the_named_interview(session):
    saved = record(session)

    ours = session.execute(
        select(MessageTable.id).where(MessageTable.interview_id == OURS)
    ).scalar_one()
    row = session.get(AnswerInputEventTable, saved.id)

    assert row is not None
    assert row.message_id == ours
    assert row.interview_id == OURS
    assert (saved.kind, saved.length, saved.duration_ms) == ("paste", 120, None)


def test_a_question_of_another_interview_is_not_found(session):
    """Both transcripts have a message 1; the token's interview decides."""
    record(session, interview_id=THEIRS)

    theirs = session.execute(
        select(MessageTable.id).where(MessageTable.interview_id == THEIRS)
    ).scalar_one()
    assert session.execute(
        select(AnswerInputEventTable.message_id)
    ).scalars().all() == [theirs]

    with pytest.raises(NoResultFound):
        record(session, message_id=99)


def test_the_transcript_carries_the_events_in_order(session):
    record(session, kind=AnswerInputEventKind.COPY, length=40)
    record(session, kind=AnswerInputEventKind.LEFT_PAGE, length=None, duration_ms=9000)

    (question,) = InterviewRepository(session).get_messages(OURS, PROJECT)

    assert [event.kind for event in question.input_events] == ["copy", "left_page"]


def test_deleting_an_interview_deletes_its_events(session):
    record(session)
    record(session, interview_id=THEIRS)

    session.execute(delete(InterviewTable).where(InterviewTable.id == OURS))
    session.commit()

    left = session.execute(select(AnswerInputEventTable.interview_id)).scalars().all()
    assert left == [THEIRS]


@pytest.mark.parametrize(
    "event",
    [
        # A paste, drop or copy is measured in characters...
        {"kind": "paste"},
        {"kind": "copy", "length": 3, "duration_ms": 10},
        # ...and leaving the page in time.
        {"kind": "left_page"},
        {"kind": "left_page", "length": 3, "duration_ms": 10},
        {"kind": "drop", "length": -1},
    ],
)
def test_an_event_takes_the_measure_of_its_kind(event):
    with pytest.raises(ValidationError):
        AnswerInputEventCreate(message_id=1, **event)


def test_events_export_as_counts_on_the_question_row():
    when = datetime.datetime(2026, 12, 14, 12, 0, tzinfo=datetime.UTC)
    interview_id = uuid.uuid4()

    def event(kind, length=None, duration_ms=None):
        return AnswerInputEventPublic(
            id=uuid.uuid4(),
            kind=kind,
            length=length,
            duration_ms=duration_ms,
            created_at=when,
        )

    def message(events):
        return MessagePublic(
            id=uuid.uuid4(),
            message_id=1,
            content="What do you think of the new bus routes?",
            role=MessageRole.ASSISTANT,
            interview_id=interview_id,
            project_id=PROJECT,
            created_at=when,
            interview_type=InterviewType.DISTRIBUTED,
            input_events=events,
        )

    frame = messages_to_dataframe(
        [
            message(
                [
                    event(AnswerInputEventKind.PASTE, length=100),
                    event(AnswerInputEventKind.PASTE, length=20),
                    event(AnswerInputEventKind.BLOCKED_PASTE, length=300),
                    event(AnswerInputEventKind.COPY, length=40),
                    event(AnswerInputEventKind.LEFT_PAGE, duration_ms=12_340),
                ]
            ),
            message([]),
        ]
    )

    assert frame["n_pastes"].to_list() == [2, 0]
    assert frame["pastes_chars"].to_list() == [120, 0]
    assert frame["n_drops"].to_list() == [0, 0]
    assert frame["n_blocked_pastes"].to_list() == [1, 0]
    assert frame["blocked_pastes_chars"].to_list() == [300, 0]
    assert frame["n_blocked_drops"].to_list() == [0, 0]
    assert frame["n_copies"].to_list() == [1, 0]
    assert frame["copies_chars"].to_list() == [40, 0]
    assert frame["n_left_page"].to_list() == [1, 0]
    assert frame["left_page_seconds"].to_list() == [12.3, 0.0]
    assert frame.schema["input_events"] == pl.String
    assert frame["input_events"].to_list()[1] == ""

    assert "left_page" in fix_nested_columns(frame).write_csv()
    buffer = io.BytesIO()
    write_messages_xlsx(frame, buffer)
    assert buffer.getvalue()
