"""Tests that a message sent by the interview's security check keeps its
marker through the database, so a resumed interview replays it in a modal
rather than as a chat message."""

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.interview_guides.types import (
    ConditionAction,
    SecurityIntervention,
    SecurityOverride,
)
from ainterviewer.types import MessageRole, MessageType
from app.api.websockets.interviews.replay import replay_history
from app.api.websockets.schemas import (
    HistoryFrame,
    MessageFrame,
    SecurityFrame,
    ServerFrame,
)
from app.db.repositories.interview import InterviewRepository
from app.db.tables import Base, InterviewTable
from app.types import InterviewType

PROJECT = uuid.uuid4()
INTERVIEW = uuid.uuid4()

INTERVENTION = SecurityIntervention(
    action=ConditionAction.SKIP_PROBES, respondent_override=True
)


@pytest.fixture
def interviews():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        # Messages read back carry their interview's type.
        session.add(
            InterviewTable(
                id=INTERVIEW,
                project_id=PROJECT,
                interview_guide=InterviewGuide(),
                type=InterviewType.MANUAL_TEST,
            )
        )
        session.flush()
        yield InterviewRepository(session)


def insert(
    interviews: InterviewRepository,
    message_id: int,
    role: MessageRole,
    security_intervention: SecurityIntervention | None = None,
) -> None:
    interviews.insert_message(
        message_id=message_id,
        content=f"Message {message_id}",
        role=role,
        interview_id=INTERVIEW,
        project_id=PROJECT,
        security_intervention=security_intervention,
    )


def message_ids(replayed: list[ServerFrame]) -> list[int]:
    """The ids of the replayed messages, every frame of which must be one."""
    ids = []
    for frame in replayed:
        assert isinstance(frame, HistoryFrame | MessageFrame | SecurityFrame)
        ids.append(frame.message_id)
    return ids


def insert_override(interviews: InterviewRepository, message_id: int) -> None:
    """The respondent's answer to an intervention, as the interviewer stores it."""
    interviews.insert_message(
        message_id=message_id,
        content=SecurityOverride.OVERRIDE,
        role=MessageRole.USER,
        message_type=MessageType.SECURITY_OVERRIDE,
        include_in_history=False,
        interview_id=INTERVIEW,
        project_id=PROJECT,
    )


def test_marker_is_stored(interviews):
    insert(interviews, 0, MessageRole.ASSISTANT, INTERVENTION)
    insert(interviews, 1, MessageRole.ASSISTANT)

    intervention, question = interviews.get_messages(INTERVIEW, PROJECT)

    assert intervention.security_intervention == INTERVENTION
    assert question.security_intervention is None


def test_marker_is_replayed_in_history(interviews):
    insert(interviews, 0, MessageRole.ASSISTANT, INTERVENTION)
    insert(interviews, 1, MessageRole.ASSISTANT)

    replayed, _ = replay_history(interviews.get_messages(INTERVIEW, PROJECT))

    intervention, question = replayed
    assert isinstance(intervention, HistoryFrame)
    assert intervention.security_intervention == INTERVENTION
    assert isinstance(question, MessageFrame)


def test_marker_is_replayed_on_last_message(interviews):
    # An intervention still waiting on the respondent when they reconnect.
    insert(interviews, 0, MessageRole.USER)
    insert(interviews, 1, MessageRole.ASSISTANT, INTERVENTION)

    replayed, _ = replay_history(interviews.get_messages(INTERVIEW, PROJECT))

    # Live again, so its modal opens again.
    assert replayed[-1] == SecurityFrame(
        message_id=1,
        content="Message 1",
        action=INTERVENTION.action,
        respondent_override=INTERVENTION.respondent_override,
    )


def test_override_answer_is_stored(interviews):
    insert(interviews, 0, MessageRole.ASSISTANT, INTERVENTION)
    insert_override(interviews, 1)

    _, override = interviews.get_messages(INTERVIEW, PROJECT)

    assert override.message_type == MessageType.SECURITY_OVERRIDE
    assert override.content == SecurityOverride.OVERRIDE


def test_override_answer_is_not_replayed(interviews):
    # Given in the modal, so it has no place in the chat.
    insert(interviews, 0, MessageRole.ASSISTANT, INTERVENTION)
    insert_override(interviews, 1)
    insert(interviews, 2, MessageRole.ASSISTANT)

    replayed, _ = replay_history(interviews.get_messages(INTERVIEW, PROJECT))

    assert message_ids(replayed) == [0, 2]


def test_override_answer_is_not_replayed_last(interviews):
    insert(interviews, 0, MessageRole.ASSISTANT, INTERVENTION)
    insert_override(interviews, 1)

    replayed, _ = replay_history(interviews.get_messages(INTERVIEW, PROJECT))

    assert message_ids(replayed) == [0]
