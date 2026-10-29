"""The client wire format of `/ws/ai`: what the respondent's browser sends and
receives.

Owned here, not by the library: every runtime version's events are translated
into these shapes (see `interviews/events.py`), so the frontend sees one format
whichever runtime version runs the interview.
"""

from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from ainterviewer.interview_guides.media import Image
from ainterviewer.interview_guides.survey_items import SurveyItem
from ainterviewer.interview_guides.types import SecurityIntervention
from ainterviewer.types import Feedback, MessageRole, MessageType


class ReceivedData(BaseModel):
    type: Literal["message", "image", "audio"]
    message_type: MessageType | None = None
    content: str
    filename: str | None = Field(None, description="filename for media asset")

    @model_validator(mode="after")
    def validate_model(self) -> Self:
        if self.filename is not None and self.type == "message":
            raise ValueError(
                "Cannot specify filename for messages with `type == 'message'`"
            )
        return self


class _OutgoingData(BaseModel):
    content: str
    role: MessageRole
    message_id: int
    feedback: Feedback | None = None
    image: Image | list[Image] | None = None
    survey_item: SurveyItem | None = None
    security_intervention: SecurityIntervention | None = None

    def model_dump(self, **kwargs):
        # NOTE:
        # Set 'json' mode as default if not explicitly overridden
        if "mode" not in kwargs:
            kwargs["mode"] = "json"
        return super().model_dump(**kwargs)


class OutgoingHistoryMessage(_OutgoingData):
    type: Literal["history"] = "history"


class OutgoingMessage(_OutgoingData):
    type: Literal["message"] = "message"
    can_answer: bool = True
    # Whether the respondent may skip this question (the guide's `can_skip`).
    # A skip sent for one that cannot be is ignored.
    can_skip: bool = True
    user_image: bool = False
    progress: float | None = Field(default=None, ge=0, le=100)
    is_probe: bool = False
    # The guide question this message belongs to: one it asks as its main
    # question or a probe, or one it interrupts (a security intervention).
    # None outside any question (introduction, outro) and on timed messages.
    # Lets a client tell which question it is answering without counting
    # messages, which shuffling and conditions make unreliable.
    question_id: UUID | None = None
    # A timed message the guide asks to be shown in a modal rather than in
    # the chat.
    as_modal: bool = False


class OutgoingData(BaseModel):
    type: Literal["data"] = "data"
    content: str | None = None
    progress: float | None = Field(default=None, ge=0, le=100)
    error: Literal["InstanceInitializing", "InferenceError"] | None = None

    def model_dump(self, **kwargs):
        # NOTE:
        # Sets 'json' mode as default if not explicitly overridden
        if "mode" not in kwargs:
            kwargs["mode"] = "json"

        return super().model_dump(**kwargs)
