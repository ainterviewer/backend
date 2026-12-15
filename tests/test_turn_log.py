"""The interview socket logs one line per turn, and never what was said."""

import logging
import uuid

import pytest

from ainterviewer.interfaces import OutgoingData, OutgoingMessage
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import MessageRole
from app.api.websockets.handler import WebsocketMessageHandler

INTERVIEW = uuid.UUID("674f2870-7372-4f5b-b3c3-3917bc891eb3")
QUESTION = uuid.UUID("9c1e44d2-0000-4000-8000-000000000000")
ANSWER = "My salary is 41,000 and I hate my manager"


class FakeSocket:
    def __init__(self, *incoming):
        self.incoming = list(incoming)

    async def send_json(self, data):
        pass

    async def receive_json(self):
        return self.incoming.pop(0)


def _message(message_id, content="What do you do?", **fields):
    return OutgoingMessage(
        content=content, role=MessageRole.ASSISTANT, message_id=message_id, **fields
    )


def _handler(*answers):
    socket = FakeSocket(*({"type": "message", "content": a} for a in answers))
    return WebsocketMessageHandler(socket, uuid.uuid4(), INTERVIEW)  # ty:ignore[invalid-argument-type]


def _turns(caplog):
    return [
        " ".join(r.getMessage().split()) for r in caplog.records if r.name == "turn"
    ]


@pytest.mark.anyio
async def test_a_turn_is_its_answer_and_its_reply_and_never_what_was_said(caplog):
    caplog.set_level(logging.INFO, logger="turn")
    handler = _handler(ANSWER, ANSWER)

    await handler.send_data(_message(1, question_id=QUESTION))
    await handler.receive_message(2)
    await handler.send_data(OutgoingData(progress=50))
    await handler.send_data(_message(3, is_probe=True, question_id=QUESTION))
    await handler.receive_message(4)

    answer, reply, _ = _turns(caplog)
    assert answer.endswith("answer interview 674f2870 message 2")
    assert reply.endswith("probe interview 674f2870 message 3 question 9c1e44d2")
    assert "salary" not in caplog.text


@pytest.mark.anyio
async def test_a_skip_is_logged_as_one(caplog):
    caplog.set_level(logging.INFO, logger="turn")
    handler = _handler(CustomToken.skip_question)

    await handler.send_data(_message(1, question_id=QUESTION))
    await handler.receive_message(2)

    (skip,) = _turns(caplog)
    assert skip.endswith("skip interview 674f2870 message 2")


@pytest.mark.anyio
async def test_the_end_of_an_interview_is_logged_as_it_is_sent(caplog):
    caplog.set_level(logging.INFO, logger="turn")
    handler = _handler(ANSWER)

    await handler.receive_message(1)
    await handler.send_data(_message(2, content="Thanks for your time"))
    await handler.send_data(_message(3, content=CustomToken.end_of_interview))

    answer, end = _turns(caplog)
    # Nothing was sent on this connection before the answer: a reconnect.
    assert answer == "- answer interview 674f2870 message 1"
    assert end.endswith("end interview 674f2870 message 3")


@pytest.mark.anyio
async def test_messages_before_the_first_answer_are_no_reply(caplog):
    caplog.set_level(logging.INFO, logger="turn")
    handler = _handler(ANSWER)

    await handler.send_data(_message(1, content="Welcome"))
    await handler.send_data(_message(2, question_id=QUESTION))
    await handler.receive_message(3)

    (answer,) = _turns(caplog)
    assert answer.endswith("answer interview 674f2870 message 3")
