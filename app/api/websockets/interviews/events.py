"""What becomes of each event a worker sends during an interview session."""

import logging
from collections.abc import Callable
from typing import Any

from pydantic import UUID4

from ainterviewer.compat import upgrade_event
from ainterviewer.events import (
    ChunkEmitted,
    Error,
    GuideUpdated,
    InputRequested,
    InterviewEnded,
    MessageEmitted,
    OutboundEvent,
    Progress,
    TaskRecorded,
    UserMessageRecorded,
    outbound_event_adapter,
)
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import InterviewStatus, MessageRole

from ....db.crud import InterviewDataBase
from ....services.embeddings.queue import QueueEmbedder
from ..handler import WebsocketMessageHandler
from ..schemas import (
    ControlFrame,
    MessageFrame,
    ProgressFrame,
    SecurityFrame,
    ServerFrame,
)

logger = logging.getLogger(__name__)


class EventSink:
    """Takes a worker's events, in its runtime version's shape, and records
    and relays them as this backend always has: into the message, task and
    interview tables, onto the chunk queue, and to the respondent as client
    frames.

    Each event is upgraded to this backend's schema first, so whatever the
    runtime version, everything stored and sent is in this backend's shapes.
    """

    def __init__(
        self,
        *,
        respondent: WebsocketMessageHandler,
        db: InterviewDataBase,
        project_id: UUID4,
        interview_id: UUID4,
        last_message_id: int,
        time_spent: Callable[[], int],
        embedder: QueueEmbedder | None,
    ):
        self.respondent = respondent
        self.db = db
        self.project_id = project_id
        self.interview_id = interview_id
        # The highest message id stored, which the end-of-interview row
        # follows.
        self.last_message_id = last_message_id
        self.time_spent = time_spent
        self.embedder = embedder
        # Audio answers' recordings, by the message id the answer is recorded
        # under, until the engine records it.
        self.audio_files: dict[int, str] = {}
        self.ended = False
        # Whether the worker waits on the respondent: the last event was an
        # input request.
        self.waiting_for_input = False
        # Whether events go on to the respondent. Off once the session has
        # stopped and only what the worker still sends is stored.
        self.forwarding = True

    async def handle(self, data: dict[str, Any]) -> OutboundEvent:
        event = outbound_event_adapter.validate_python(upgrade_event(data))

        match event:
            case MessageEmitted():
                self._insert_message(
                    event.message_id,
                    content=event.content,
                    role=MessageRole.ASSISTANT,
                    message_type=event.message_type,
                    can_answer=event.can_answer,
                    include_in_history=event.include_in_history,
                    survey_item=event.survey_item,
                    image=event.image,
                    section=event.section,
                    main_question=event.main_question,
                    sub_question=event.sub_question,
                    section_id=event.section_id,
                    question_id=event.question_id,
                    is_introduction=event.is_introduction,
                    outro=event.outro,
                    timed_message_id=event.timed_message_id,
                    skipped_by_condition=event.skipped_by_condition,
                    security_intervention=event.security_intervention,
                    suggested_probe=event.suggested_probe,
                )
                await self._show(event)

            case UserMessageRecorded():
                self._insert_message(
                    event.message_id,
                    content=event.content,
                    role=MessageRole.USER,
                    message_type=event.message_type,
                    include_in_history=event.include_in_history,
                    section=event.section,
                    main_question=event.main_question,
                    sub_question=event.sub_question,
                    section_id=event.section_id,
                    question_id=event.question_id,
                    audio_file=self.audio_files.pop(event.message_id, None),
                )

            case TaskRecorded():
                self.db.interviews.insert_task(
                    interview_id=self.interview_id,
                    project_id=self.project_id,
                    **event.model_dump(exclude={"type", "schema_version"}),
                )

            case ChunkEmitted():
                if self.embedder is not None:
                    await self.embedder.embed_chunk(event.chunk)

            case GuideUpdated():
                # Both copies: the worker's own, which the next session's
                # `Init` hands back, and this library's, upgraded.
                self.db.interviews.update_interview_guide(
                    self.project_id,
                    self.interview_id,
                    event.guide,
                    runtime_guide=data["guide"],
                )

            case Progress():
                await self._send(ProgressFrame(progress=event.progress))

            case InterviewEnded():
                self.ended = True
                self.db.interviews.update_interview_status(
                    self.project_id,
                    self.interview_id,
                    status=InterviewStatus.COMPLETED,
                    time_spent=self.time_spent(),
                    end_reason=event.reason,
                )
                # The row the frontend, the exports and a reconnect read to
                # tell a finished interview.
                self._insert_message(
                    self.last_message_id + 1,
                    content=CustomToken.end_of_interview,
                    role=MessageRole.ASSISTANT,
                    can_answer=False,
                )
                await self._send(ControlFrame(action="end"))

            case Error():
                # The session is over. Whether the respondent waits for
                # another is the relay's to decide (`run_with_waits`).
                pass

            case InputRequested():
                pass

        self.waiting_for_input = isinstance(event, InputRequested)
        return event

    def _insert_message(self, message_id: int, **fields: Any) -> None:
        self.db.interviews.insert_message(
            message_id=message_id,
            interview_id=self.interview_id,
            project_id=self.project_id,
            **fields,
        )
        self.last_message_id = max(self.last_message_id, message_id)

    async def _show(self, event: MessageEmitted) -> None:
        """An interviewer's message, as the respondent sees it."""
        # Recorded, never shown.
        if event.skipped_by_condition:
            return

        if (intervention := event.security_intervention) is not None:
            await self._send(
                SecurityFrame(
                    message_id=event.message_id,
                    content=event.content,
                    action=intervention.action,
                    respondent_override=intervention.respondent_override,
                )
            )
            return

        if event.progress is not None:
            await self._send(ProgressFrame(progress=event.progress))

        await self._send(
            MessageFrame(
                message_id=event.message_id,
                content=event.content,
                image=event.image,
                survey_item=event.survey_item,
                can_answer=event.can_answer,
                can_skip=event.can_skip,
                user_image=event.user_image,
                is_probe=event.is_probe,
                # A timed message stands at a question without asking it.
                question_id=None if event.timed_message_id else event.question_id,
                timed=event.timed_message_id is not None,
                as_modal=event.as_modal,
            )
        )

    async def _send(self, frame: ServerFrame) -> None:
        if self.forwarding:
            await self.respondent.send(frame)
