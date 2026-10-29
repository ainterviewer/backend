from fastapi import WebSocket

from ainterviewer.events import (
    InputEvent,
    InputKind,
    InputRequested,
    SecurityOverrideAnswer,
    UserMessage,
)
from ainterviewer.interview_guides.types import SecurityOverride
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import MessageType

from .schemas import ReceivedData


class WebsocketMessageHandler:
    """Reads the respondent's answers off the client websocket, as the input
    events a worker takes."""

    def __init__(self, websocket: WebSocket):
        self.ws: WebSocket = websocket

    async def read_answer(
        self, request: InputRequested, audio_files: dict[int, str]
    ) -> InputEvent:
        """The respondent's next frame, as the answer to `request`.

        An audio answer's recording stays here, in `audio_files` under the
        id the answer will be recorded with: the engine has no use for it.
        """
        data = ReceivedData(**await self.ws.receive_json())

        if request.expects == InputKind.SECURITY_OVERRIDE:
            # Given in the intervention's modal, as the content of a message.
            return SecurityOverrideAnswer(
                message_id=request.message_id,
                answer=SecurityOverride(data.content),
            )

        if data.type == "image":
            # Images are uploaded over HTTP; no answer arrives as one.
            raise ValueError("Image answers are not supported")

        if data.type == "audio" and data.filename is not None:
            audio_files[request.message_id] = data.filename

        if data.content == CustomToken.skip_question:
            return UserMessage(message_id=request.message_id, skip=True)

        return UserMessage(
            message_id=request.message_id,
            content=data.content,
            message_type=MessageType.AUDIO
            if data.type == "audio"
            else MessageType.TEXT,
        )
