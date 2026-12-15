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
from ainterviewer.logs import format_duration
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import MessageType

# One line per turn, beside the `access` lines, rather than this module's
# name: how long the respondent waited for the interview's reply, what the
# reply was, and to which interview and question. Never what either side
# wrote: the transcript is in the database, and logs are not where research
# data goes.
turn_logger = logging.getLogger("turn")


class WebsocketMessageHandler(IOProtocol):
    def __init__(self, websocket: WebSocket, project_id: UUID4, interview_id: UUID4):
        self.ws: WebSocket = websocket
        self.project_id = project_id
        self.interview_id = interview_id
        # The turn under way: when the respondent's answer arrived, and the
        # last message the interview sent since, with when it went out.
        self.answered_at: float | None = None
        self.reply: OutgoingMessage | None = None
        self.replied_at = 0.0

    async def send_data(self, data: OutgoingData | OutgoingMessage):
        await self.ws.send_json(data.model_dump())
        if self.answered_at is None or not isinstance(data, OutgoingMessage):
            return
        self.reply, self.replied_at = data, time.perf_counter()
        # Nothing is received after the end, so its turn is logged now.
        if data.content == CustomToken.end_of_interview:
            self.log_turn()

    def log_turn(self) -> None:
        """Log the turn under way, if the interview replied to an answer.

        Its time runs from the answer to the last message sent before the
        interview waits again, the one the respondent answers next: a probe
        that follows feedback or a timed message counts in full.
        """
        reply, answered_at = self.reply, self.answered_at
        self.answered_at, self.reply = None, None
        if reply is None or answered_at is None:
            return
        ms = round((self.replied_at - answered_at) * 1000)
        question = (
            f" question {str(reply.question_id)[:8]}" if reply.question_id else ""
        )
        turn_logger.info(
            "%s %-8s interview %s message %d%s",
            format_duration(ms),
            reply_kind(reply),
            # The first block of the UUID, as the access log's paths show it.
            str(self.interview_id)[:8],
            reply.message_id,
            question,
        )

    async def receive_message(
        self,
        message_id: int,
        message_type: MessageType | None = None,
    ) -> tuple[str, MessageType, str | None]:
        self.log_turn()
        data = ReceivedData(**await self.ws.receive_json())
        self.answered_at = time.perf_counter()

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
