"""The client wire format of `/ws/ai`: what the respondent's browser sends and
receives, one JSON object per frame, told apart by `type`.

Owned here, not by the library: every runtime version's events are translated
into these frames (see `interviews/events.py`), so the frontend sees one format
whichever runtime version runs the interview. Nothing the engine keeps to
itself -- tasks, chunks, structure, failure details -- has a frame.
"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from ainterviewer.interview_guides.media import Image
from ainterviewer.interview_guides.survey_items import SurveyItem
from ainterviewer.interview_guides.types import (
    SecurityAction,
    SecurityIntervention,
    SecurityOverride,
)
from ainterviewer.types import Feedback, MessageRole


def _type_required(schema: dict) -> None:
    required = schema.setdefault("required", [])
    if "type" not in required:
        required.insert(0, "type")


class _Frame(BaseModel):
    # `type` has a default, so building a frame never repeats it, but every
    # frame on the wire carries it: the schema says so, and a generated
    # client can tell the frames apart by it.
    model_config = ConfigDict(json_schema_extra=_type_required)


# ── Server → client ──────────────────────────────────────────────────────────


class MessageFrame(_Frame):
    """A message from the interviewer, shown as it arrives."""

    type: Literal["message"] = "message"
    message_id: int
    content: str
    image: Image | list[Image] | None = None
    survey_item: SurveyItem | None = None
    feedback: Feedback | None = None
    # False for a message nothing answers, e.g. the introduction: more
    # follows without the respondent.
    can_answer: bool = True
    # Whether the respondent may skip this question (the guide's `can_skip`).
    # A skip sent for one that cannot be is ignored.
    can_skip: bool = True
    user_image: bool = False
    is_probe: bool = False
    # The guide question this asks, as its main question or one of its
    # probes; None outside any question (introduction, outro) and on timed
    # messages.
    # Lets a client tell which question it is answering without counting
    # messages, which shuffling and conditions make unreliable.
    question_id: UUID | None = None
    # A timed message: sent when its time came, together with the question or
    # probe it goes out with, so the client gives it a moment to be read
    # before showing what follows.
    timed: bool = False
    # A timed message the guide asks to be shown in a modal rather than in
    # the chat.
    as_modal: bool = False


class HistoryFrame(_Frame):
    """A message from an earlier session, replayed on reconnect."""

    type: Literal["history"] = "history"
    message_id: int
    role: MessageRole
    content: str
    image: Image | list[Image] | None = None
    # A survey question's item, which the client pairs with the stored answer
    # after it to draw the item read-only, as it looked when it was answered.
    survey_item: SurveyItem | None = None
    feedback: Feedback | None = None
    # Set on a security intervention, which was shown in a modal rather than
    # in the chat.
    security_intervention: SecurityIntervention | None = None


class ProgressFrame(_Frame):
    type: Literal["progress"] = "progress"
    progress: float = Field(ge=0, le=100)


class SecurityFrame(_Frame):
    """A security intervention, shown in a modal rather than in the chat.

    With `respondent_override` the interview waits for a
    `SecurityOverrideFrame`; without it, it goes on by itself.
    """

    type: Literal["security"] = "security"
    message_id: int
    content: str
    action: SecurityAction
    respondent_override: bool


class ControlFrame(_Frame):
    """The session is over: the interview `end`ed, or the client must
    `restart` with a new one -- this one is gone or was never there."""

    type: Literal["control"] = "control"
    action: Literal["end", "restart"]


class WaitingFrame(_Frame):
    """The interview's model cannot answer yet -- an instance starting
    (`starting`), or a provider turning requests away for now (`busy`) --
    sent the moment the backend hears of it.

    The backend runs the turn again after `retry_after` seconds on the same
    socket, and sends another should it have to wait again; the client keeps
    the socket, says why the reply is late, and takes the notice down when
    the next message arrives. When waiting will not help, or has gone on too
    long, an `ErrorFrame` follows instead."""

    type: Literal["waiting"] = "waiting"
    reason: Literal["starting", "busy"]
    retry_after: int


class RedirectFrame(_Frame):
    """After the end of a distributed interview whose project redirects that
    ending: the client leaves for `url` once `delay_seconds` have passed."""

    type: Literal["redirect"] = "redirect"
    url: str
    delay_seconds: int


class ErrorFrame(_Frame):
    """The interview cannot continue: trying again would fail the same way,
    or waiting for its model has gone on too long. The cause stays in the
    backend's log."""

    type: Literal["error"] = "error"


type ServerFrame = Annotated[
    MessageFrame
    | HistoryFrame
    | ProgressFrame
    | SecurityFrame
    | ControlFrame
    | WaitingFrame
    | RedirectFrame
    | ErrorFrame,
    Field(discriminator="type"),
]

server_frame_adapter: TypeAdapter[ServerFrame] = TypeAdapter(ServerFrame)


# ── Client → server ──────────────────────────────────────────────────────────


class AnswerFrame(_Frame):
    """The respondent's answer to the question waiting: typed, transcribed
    from a recording, or a survey item's value."""

    type: Literal["answer"] = "answer"
    content: str
    # The recording a transcribed answer came from.
    audio_filename: str | None = None


class SkipFrame(_Frame):
    """The respondent skips the question waiting."""

    type: Literal["skip"] = "skip"


class SecurityOverrideFrame(_Frame):
    """The respondent's answer to a security intervention that waits for one."""

    type: Literal["security_override"] = "security_override"
    answer: SecurityOverride


type ClientFrame = Annotated[
    AnswerFrame | SkipFrame | SecurityOverrideFrame, Field(discriminator="type")
]

client_frame_adapter: TypeAdapter[ClientFrame] = TypeAdapter(ClientFrame)
