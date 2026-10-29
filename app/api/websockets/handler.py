from fastapi import WebSocket

from ainterviewer.events import (
    InputEvent,
    InputKind,
    InputRequested,
    SecurityOverrideAnswer,
    UserMessage,
)
from ainterviewer.types import MessageType

from .schemas import (
    AnswerFrame,
    SecurityOverrideFrame,
    ServerFrame,
    SkipFrame,
    client_frame_adapter,
)


class UnexpectedFrame(ValueError):
    """The respondent sent something other than an answer to what is asked."""


class WebsocketMessageHandler:
    """The respondent's end of an interview session: frames out, and answers
    back as the input events a worker takes."""

    def __init__(self, websocket: WebSocket):
        self.ws: WebSocket = websocket

    async def send(self, frame: ServerFrame) -> None:
        await self.ws.send_text(frame.model_dump_json())

    async def read_answer(
        self, request: InputRequested, audio_files: dict[int, str]
    ) -> InputEvent:
        """The respondent's next frame, as the answer to `request`.

        An audio answer's recording stays here, in `audio_files` under the
        id the answer will be recorded with: the engine has no use for it.
        """
        frame = client_frame_adapter.validate_json(await self.ws.receive_text())
        overriding = request.expects == InputKind.SECURITY_OVERRIDE

        match frame:
            case SecurityOverrideFrame() if overriding:
                return SecurityOverrideAnswer(
                    message_id=request.message_id, answer=frame.answer
                )

            case SkipFrame() if not overriding:
                return UserMessage(message_id=request.message_id, skip=True)

            case AnswerFrame() if not overriding:
                if frame.audio_filename is not None:
                    audio_files[request.message_id] = frame.audio_filename

                return UserMessage(
                    message_id=request.message_id,
                    content=frame.content,
                    message_type=MessageType.AUDIO
                    if frame.audio_filename is not None
                    else MessageType.TEXT,
                )

        raise UnexpectedFrame(f"A {frame.type} frame, waiting for {request.expects}")
