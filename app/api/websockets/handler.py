import logging
import time

from fastapi import WebSocket
from pydantic import UUID4

from ainterviewer.interfaces import (
    IOProtocol,
    OutgoingData,
    OutgoingMessage,
    ReceivedData,
)
from ainterviewer.logs import log_columns
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import MessageType

# Two lines per turn, in the `access` columns, rather than under this
# module's name: the respondent's answer, with how long they took over it,
# and the interview's reply, with how long they waited for it and what it
# was. Never what either side wrote: the transcript is in the database, and
# logs are not where research data goes.
turn_logger = logging.getLogger("turn")

# A reply waits on the model, so a few seconds is usual.
SLOW_REPLY = (5000, 15_000)


class WebsocketMessageHandler(IOProtocol):
    def __init__(self, websocket: WebSocket, project_id: UUID4, interview_id: UUID4):
        self.ws: WebSocket = websocket
        self.project_id = project_id
        self.interview_id = interview_id
        # When the interview last sent a message, which the next answer is
        # timed from.
        self.sent_at: float | None = None
        # The turn under way: when the respondent's answer arrived, and the
        # last message the interview sent since, with when it went out.
        self.answered_at: float | None = None
        self.reply: OutgoingMessage | None = None
        self.replied_at = 0.0

    async def send_data(self, data: OutgoingData | OutgoingMessage):
        await self.ws.send_json(data.model_dump())
        if not isinstance(data, OutgoingMessage):
            return
        self.sent_at = time.perf_counter()
        if self.answered_at is None:
            return
        self.reply, self.replied_at = data, self.sent_at
        # Nothing is received after the end, so its turn is logged now.
        if data.content == CustomToken.end_of_interview:
            self.log_reply()

    def log_reply(self) -> None:
        """Log the reply to the turn under way, if the interview sent one.

        Its time runs from the answer to the last message sent before the
        interview waits again, the one the respondent answers next: a probe
        that follows feedback or a timed message counts in full.
        """
        reply, answered_at = self.reply, self.answered_at
        self.answered_at, self.reply = None, None
        if reply is None or answered_at is None:
            return
        question = (
            f" question {str(reply.question_id)[:8]}" if reply.question_id else ""
        )
        self.log(
            round((self.replied_at - answered_at) * 1000),
            reply_kind(reply),
            f"message {reply.message_id}{question}",
            slow=SLOW_REPLY,
        )

    def log_answer(
        self, data: ReceivedData, message_id: int, arrived_at: float
    ) -> None:
        """Log an answer's arrival and how long the respondent took over it,
        from the message before; `-` for the first after a reconnect."""
        taken = (
            None if self.sent_at is None else round((arrived_at - self.sent_at) * 1000)
        )
        # Their time is theirs to take: never colored as slow.
        self.log(taken, answer_kind(data), f"message {message_id}", slow=None)

    def log(
        self, ms: int | None, kind: str, rest: str, *, slow: tuple[int, int] | None
    ) -> None:
        # The first block of the UUID, as the access log's paths show it.
        interview = str(self.interview_id)[:8]
        log_columns(
            turn_logger, None, ms, kind, f"interview {interview} {rest}", slow=slow
        )

    async def receive_message(
        self,
        message_id: int,
        message_type: MessageType | None = None,
    ) -> tuple[str, MessageType, str | None]:
        self.log_reply()
        data = ReceivedData(**await self.ws.receive_json())
        self.answered_at = time.perf_counter()
        self.log_answer(data, message_id, self.answered_at)

        if data.type in ("message", "audio"):
            text = data.content
            if not message_type:
                message_type = (
                    MessageType.AUDIO if data.type == "audio" else MessageType.TEXT
                )

        elif data.type == "image":  # noqa: SIM102 (placeholder for the image branch)
            # NOTE: The actual images are send over API, and the path is send
            # over the websocket

            if data.filename is None:
                raise ValueError()

            # image_path = (
            #     interview_storage.image_path(self.interview_id)
            #     / data.filename
            # )

            # FIXME: This should not happen in this class / method
            # image_description = self.visual_agent.describe_image(image_path)

            # TODO: Add image description to the database
            # NOTE: The image description is added to the interview_messages
            #
            # text = (
            #     "The user uploaded an image with the following description:\n\n"
            #     + image_description
            # )

        audio_file = data.filename if data.type == "audio" else None

        return text, message_type or data.type, audio_file  # ty:ignore[invalid-return-type]


def answer_kind(data: ReceivedData) -> str:
    """What the respondent sent, for the turn's log line."""
    if data.content in (CustomToken.skip_question, CustomToken.skip_section):
        return "skip"
    return {"message": "answer"}.get(data.type, data.type)


def reply_kind(reply: OutgoingMessage) -> str:
    """What the interview answered a turn with, for the turn's log line."""
    if reply.content == CustomToken.end_of_interview:
        return "end"
    if reply.security_intervention:
        return "security"
    if reply.is_probe:
        return "probe"
    if reply.survey_item:
        return "survey"
    if reply.question_id:
        return "question"
    # An introduction, an outro or a timed message.
    return "message"
