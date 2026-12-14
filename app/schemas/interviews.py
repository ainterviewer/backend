"""Interviews, their messages and the interview list."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import UUID4, AfterValidator, Field, field_validator, model_validator

from ainterviewer.interfaces import SecurityIntervention
from ainterviewer.interview_guides import Image, InterviewGuide, SurveyItem
from ainterviewer.synthesize.interviewees import InterviewSubject
from ainterviewer.types import (
    Feedback,
    Interviewer,
    InterviewStatus,
    LanguageCode,
    MessageRole,
    MessageType,
    TestType,
)

from ..types import AnswerInputEventKind, InterviewType
from .analysis import CodingPublic, MessageCommentPublic
from .common import PaginatedResponse, Schema
from .reports import MessageReportPublic


class InterviewBase(Schema):
    id: UUID4
    interview_guide: InterviewGuide | None
    language: LanguageCode = "EN"
    interviewer: Interviewer = Interviewer.AI
    status: InterviewStatus = InterviewStatus.INACTIVE
    type: InterviewType = InterviewType.DISTRIBUTED
    created_at: datetime
    last_updated: datetime | None = None
    total_time_spent: int = 0
    survey_token: str | None = None
    user_agent: str | None = None
    ip_address: str | None = None
    referer: str | None = None
    platform_version: str | None = None
    test_name: str | None = None
    #: The version of the project's content it runs; see InterviewTable.
    content_version_id: UUID4 | None = None


class InterviewPublic(InterviewBase):
    # Both default, so an interview can be returned without its transcript.
    # `n_messages` comes from the SQL expression on InterviewTable rather than
    # from `len(messages)`, so it stays correct when the messages are not
    # loaded -- see InterviewRepository.get_interview.
    n_messages: int = 0
    messages: list[MessagePublic] = []


class InterviewSummaryPublic(Schema):
    """One row of the interview list. Deliberately carries no messages: the
    list only ever renders `n_messages`, and the transcript is fetched from
    /interviews/{id}/messages when a single interview is opened."""

    id: UUID4
    language: LanguageCode = "EN"
    interviewer: Interviewer = Interviewer.AI
    status: InterviewStatus
    type: InterviewType
    created_at: datetime
    last_updated: datetime | None = None
    total_time_spent: int = 0
    n_messages: int
    #: How many of this interview's messages were flagged for review: questions
    #: the respondent reported, and answers the safety check intervened on.
    n_reports: int = 0
    #: How many times the safety check intervened, counted off the transcript
    #: -- test interviews included, which `n_reports` never flags.
    n_interventions: int = 0
    test_name: str | None = None
    #: The question a test started at, when it was started part-way through
    #: the guide. NULL for an interview run from the beginning.
    start_question_id: UUID4 | None = None
    #: Started from a shared test link rather than by a collaborator.
    via_share_link: bool = False
    #: Sends its respondent on through the project's completion redirects,
    #: though a test: started from a shared test link minted with `redirect`.
    redirects_on_completion: bool = False
    # The participant this interview belongs to, joined in from the
    # participant record. NULL for interviews that were never distributed to
    # one, and for interviews whose participant has since been deleted.
    pid: str | None = None
    #: The version of the guide it ran, joined in from `content_version_id`:
    #: its per-project number, its semver when it is a published version, and
    #: the label it was saved with. All NULL for interviews from before
    #: versions existed and for tests whose snapshot was pruned.
    version_no: int | None = None
    semver: str | None = None
    version_label: str | None = None


class MessageBase(Schema):
    message_id: int
    content: str
    role: MessageRole
    interview_id: UUID4
    project_id: UUID4
    message_type: MessageType = MessageType.TEXT
    section: int | None = None
    main_question: int | None = None
    sub_question: int | None = None
    is_introduction: bool = False
    outro: bool = False
    timed_message_id: UUID | None = None
    can_answer: bool = True
    include_in_history: bool = True
    attachment: Path | None = None
    audio_file: str | None = None
    feedback: Feedback | None = None
    created_at: datetime
    image: Image | list[Image] | None = None
    survey_item: SurveyItem | None = None
    skipped_by_condition: bool = False
    security_intervention: SecurityIntervention | None = None
    suggested_probe: str | None = None


class AnswerInputEventCreate(Schema):
    """Something the respondent did while answering, sent by their client.

    Carries no interview or project id: both come from the `interview_token`
    cookie, as with `MessageReportCreate`, so a respondent can only record
    events in their own interview.
    """

    #: Interview-scoped id of the question that was open, the latest
    #: interviewer message the respondent's client has.
    message_id: int
    kind: AnswerInputEventKind
    #: Characters pasted, dropped or copied. Not sent for `left_page`.
    length: int | None = Field(default=None, ge=0, le=10_000_000)
    #: How long the page was hidden. Only sent for `left_page`.
    duration_ms: int | None = Field(default=None, ge=0, le=7 * 24 * 3600 * 1000)

    @model_validator(mode="after")
    def _measure_fits_kind(self) -> AnswerInputEventCreate:
        if self.kind == AnswerInputEventKind.LEFT_PAGE:
            if self.duration_ms is None or self.length is not None:
                raise ValueError("left_page takes duration_ms and no length")
        elif self.length is None or self.duration_ms is not None:
            raise ValueError(f"{self.kind} takes length and no duration_ms")
        return self


class AnswerInputEventPublic(Schema):
    id: UUID4
    kind: AnswerInputEventKind
    length: int | None = None
    duration_ms: int | None = None
    created_at: datetime


class MessagePublic(MessageBase):
    id: UUID4
    codings: list[CodingPublic] = []
    comments: list[MessageCommentPublic] = []
    # Declared here, so every validation of a message reads the relationship:
    # eager-load it with the rest in `InterviewRepository._message_options`.
    reports: list[MessageReportPublic] = []
    #: What the respondent did while this question was open (pasting, copying,
    #: leaving the page). Eager-loaded like `reports`.
    input_events: list[AnswerInputEventPublic] = []

    @field_validator("comments", mode="after")
    @classmethod
    def _roots_only(
        cls, comments: list[MessageCommentPublic]
    ) -> list[MessageCommentPublic]:
        """The ORM relationship holds every comment on the message; the thread
        is exposed as roots carrying their own replies."""
        return [comment for comment in comments if comment.parent_id is None]

    interview_type: InterviewType


class IntervieweeBase(Schema):
    interview_id: UUID4
    interview_subject: InterviewSubject | str


class IntervieweeCreate(IntervieweeBase):
    pass


class IntervieweePublic(IntervieweeBase):
    id: UUID4


class InterviewFilterParams(Schema):
    """The interview list's filters, as the list endpoint takes them.

    Lets a bulk action target "everything matching" rather than ids the client
    has seen: with server-side paging it only ever holds one page of them.
    `get_interviews` takes this same model as its query parameters, so "all
    123 selected" means exactly the 123 the list counted.
    """

    interview_types: list[InterviewType] | None = None
    types: list[InterviewType] | None = None
    statuses: list[InterviewStatus] | None = None
    languages: list[str] | None = None
    created_from: datetime | None = None
    created_to: datetime | None = None
    completed: bool | None = None
    search: str | None = Field(default=None, max_length=200)
    pid: str | None = Field(default=None, max_length=200)
    reported: bool | None = None
    intervened: bool | None = None
    #: Guide versions, by the per-project number (`version_no`).
    versions: list[int] | None = None


class InterviewSelection(Schema):
    """Interviews picked either by id or by the list's filters, never both."""

    interview_ids: list[UUID4] | None = None
    filters: InterviewFilterParams | None = None

    @model_validator(mode="after")
    def _exactly_one_selection(self):
        if (self.interview_ids is None) == (self.filters is None):
            raise ValueError("Give exactly one of interview_ids or filters.")
        return self


def _known_timezone(name: str | None) -> str | None:
    if name is None:
        return None
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"Unknown time zone: {name}")
    return name


class ExportMessagesRequest(InterviewSelection):
    """`csv` and `xlsx` export the message table, `docx` and `pdf` readable
    transcripts. `archive` makes it a ZIP with one file per interview."""

    format: Literal["csv", "xlsx", "docx", "pdf"] = "csv"
    archive: bool = False
    #: IANA name the transcript times are shown in, normally the browser's.
    #: The app's own time zone when absent.
    timezone: Annotated[str | None, AfterValidator(_known_timezone)] = None


class ExportSurveyResponsesRequest(InterviewSelection):
    """The selected interviews' survey answers as one table: a row per
    interview, a column per survey item."""

    format: Literal["csv", "xlsx"] = "csv"
    #: IANA name the interview timestamps are given in, normally the browser's.
    #: The app's own time zone when absent.
    timezone: Annotated[str | None, AfterValidator(_known_timezone)] = None


class InterviewCreate(Schema):
    interviewer: Interviewer = Interviewer.AI
    interview_type: InterviewType = InterviewType.DISTRIBUTED
    test_run_id: UUID4 | None = None
    synthetic_test_type: TestType | None = None
    participant_id: UUID4 | None = None
    pid: str | None = None
    #: Start a manual test part-way through the guide: at this section's first
    #: question, or at this question. At most one; only for manual tests.
    start_section_id: UUID4 | None = None
    start_question_id: UUID4 | None = None
    #: A shared test link's token (`POST .../test_share`), in place of a
    #: collaborator's session. Only for manual tests.
    share_token: str | None = None

    # Extra context
    external_params: dict[str, Any] | None = Field(
        None,
        description="Extra query parameters, can include external user-id or the like.",
    )
    referer: str | None = Field(None, description="The referer of original request")


class MessageFeedbackRequest(Schema):
    """Feedback on one message of the caller's own interview.

    Carries no interview or project id on purpose: both come from the
    interview_token cookie, so a caller cannot leave feedback on somebody
    else's transcript by naming it. Mirrors SpeechRequest.
    """

    # Interview-scoped, so it only identifies a message together with the
    # interview the token names.
    message_id: int
    feedback: Feedback | None = None


class SpeechRequest(Schema):
    # The interview-scoped integer id of the message to synthesize. The text is
    # looked up server-side so participants can't synthesize arbitrary text.
    message_id: int


class FacetCount(Schema):
    """One selectable value of a filter, and how many rows carry it."""

    value: str
    count: int
    #: What to call the value, when the client cannot work it out itself.
    label: str | None = None


class InterviewFacets(Schema):
    """The values each interview filter can usefully offer.

    Counted server-side because the client holds a single page: it has no way
    to know which statuses or languages exist across the whole result set, let
    alone how many rows each one accounts for.
    """

    status: list[FacetCount] = []
    language: list[FacetCount] = []
    type: list[FacetCount] = []
    #: "true"/"false" rather than a set of values: the filter behind it asks
    #: whether an interview has any reported questions at all.
    reported: list[FacetCount] = []
    #: Likewise: whether the safety check intervened in an interview at all.
    intervened: list[FacetCount] = []
    #: Guide versions by `version_no`, newest first, each with its name.
    version: list[FacetCount] = []


class InterviewListResponse(PaginatedResponse[InterviewSummaryPublic]):
    """A page of interviews plus the filter options that fit the query."""

    facets: InterviewFacets = InterviewFacets()


class InterviewResumeLinkPublic(Schema):
    """The state of an interview's most recent resume link.

    Deliberately carries no token: the plaintext is shown once at creation and
    is not stored, so there is nothing here to show again. This only answers
    "is a link outstanding, and what happened to it".
    """

    created_at: datetime
    expires_at: datetime
    redeemed_at: datetime | None = None
    revoked_at: datetime | None = None
    # Precomputed rather than left to the client: "still usable" folds in the
    # clock, and a client with a skewed one would draw the wrong badge.
    redeemable: bool


class InterviewResumeLinkResponse(Schema):
    """A freshly minted resume link. The only time the URL ever exists."""

    url: str
    expires_at: datetime


class TestShareRequest(Schema):
    """What a new shared test link does."""

    #: Interviews started from the link redirect when they end, through the
    #: project's completion redirects, as distributed interviews do. They
    #: remain manual tests. The redirects are the live ones, so a pilot
    #: through a panel completes real submissions there.
    redirect: bool = False


class TestShareLinkResponse(Schema):
    """A freshly minted shared test link: anyone who opens it can try the
    project's draft, without an account, until `expires_at` or a revoke."""

    url: str
    expires_at: datetime


class InterviewResumeResponse(Schema):
    """What the interview page needs to resume after redeeming a link.

    The credential itself rides back as the httponly ``interview_token``
    cookie; these ids only tell the page which interview to reconnect to.
    """

    project_id: UUID4
    interview_id: UUID4


class MessageFeedbackResponse(Schema):
    interview_id: UUID4
    project_id: UUID4
    message_id: int
    feedback: Feedback | None


class WaitingFrame(Schema):
    """Sent over the interview websocket when the interview's model cannot
    answer yet -- an instance starting (`starting`), or a provider turning
    requests away for now (`busy`) -- the moment the backend hears of it.

    The backend runs the turn again after `retry_after` seconds on the same
    socket, and sends another frame should it have to wait again; the
    frontend keeps the socket, says why the reply is late, and takes the
    notice down when the next message arrives. When waiting will not help,
    or has gone on too long, `OutgoingData(error="InferenceError")` follows
    instead. Not an HTTP model -- it has no place in the OpenAPI schema."""

    type: Literal["waiting"] = "waiting"
    reason: Literal["starting", "busy"]
    retry_after: int


class RedirectFrame(Schema):
    """Sent over the interview websocket after the end of a distributed
    interview whose project redirects that ending: the frontend leaves for
    `url` once `delay_seconds` have passed. Not an HTTP model -- it has no
    place in the OpenAPI schema."""

    type: Literal["redirect"] = "redirect"
    url: str
    delay_seconds: int
