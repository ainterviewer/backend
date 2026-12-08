"""`InterviewRepository.get_interview` returns an interview without its
transcript unless asked, and loads none of it to do so.

Runs against an in-memory SQLite database.
"""

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.types import MessageRole
from app.db.repositories.interview import InterviewRepository
from app.db.tables import InterviewTable, ProjectFolderTable, ProjectTable
from app.types import InterviewType
from tests.helpers import create_schema

FOLDER = uuid.uuid4()
PROJECT = uuid.uuid4()
INTERVIEW = uuid.uuid4()


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    create_schema(engine)
    with Session(engine) as session:
        session.add(ProjectFolderTable(id=FOLDER, title="Folder"))
        session.add(
            ProjectTable(
                id=PROJECT, folder_id=FOLDER, title="Project", owner_id=uuid.uuid4()
            )
        )
        session.add(
            InterviewTable(
                id=INTERVIEW,
                project_id=PROJECT,
                interview_guide=InterviewGuide(),
                type=InterviewType.DISTRIBUTED,
            )
        )
        session.commit()
        interviews = InterviewRepository(session)
        for message_id, role in ((1, MessageRole.ASSISTANT), (2, MessageRole.USER)):
            interviews.insert_message(
                message_id=message_id,
                content="...",
                role=role,
                interview_id=INTERVIEW,
                project_id=PROJECT,
            )
        session.commit()
        session.expunge_all()
        yield session


def test_without_full_the_transcript_is_counted_not_loaded(session):
    interview = InterviewRepository(session).get_interview(PROJECT, INTERVIEW)

    assert interview.messages == []
    assert interview.n_messages == 2
    row = session.get(InterviewTable, INTERVIEW)
    assert "messages" in sa_inspect(row).unloaded


def test_full_includes_the_transcript(session):
    interview = InterviewRepository(session).get_interview(
        PROJECT, INTERVIEW, full=True
    )

    assert [message.message_id for message in interview.messages] == [1, 2]
    assert interview.n_messages == 2
