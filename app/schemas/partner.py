"""The partner API (`/api/v1`) and what webhooks carry.

These models are a contract with partners, not with the dashboard: change
them by adding fields, never by renaming or reshaping one. They are separate
from the dashboard's models (`InterviewSummaryPublic`, `MessagePublic`) so
that a change the dashboard needs never changes what a partner receives.
`tests/test_partner_api.py` snapshots the partner OpenAPI document, so any
change to it is a deliberate diff.
"""

from __future__ import annotations

import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, Field

from ainterviewer.types import InterviewEndReason, InterviewStatus, LanguageCode

from ..types import ApiScope, InterviewType
from ..utils import as_aware
from .common import Schema


def _utc(value: datetime.datetime) -> datetime.datetime:
    # Stored times are app wall clock (`AppDateTime`); a partner gets UTC.
    return as_aware(value).astimezone(datetime.UTC)


UtcDateTime = Annotated[datetime.datetime, AfterValidator(_utc)]


class PartnerInterviewPublic(Schema):
    """An interview, without anything that was said in it: what
    `GET /interviews/{id}` returns and what a webhook's `data` holds."""

    interview_id: UUID
    project_id: UUID
    folder_id: UUID
    type: InterviewType
    status: InterviewStatus
    #: How a completed interview ended: `finished`, `condition` (screened out
    #: by the guide, declined consent included) or `security`. NULL until it
    #: has.
    end_reason: InterviewEndReason | None
    language: LanguageCode
    #: The published version it runs ("2.1.0"). NULL for a test, which runs
    #: the draft, and for interviews from before versions existed.
    content_version: str | None
    created_at: UtcDateTime
    started_at: UtcDateTime | None
    last_updated: UtcDateTime | None
    total_time_spent: int
    n_messages: int
    participant_id: UUID | None
    #: The values of the project's link parameters: usually the partner's own
    #: respondent id, which is how they match the interview to their records.
    external_params: dict[str, Any] | None


class PartnerInterviewParams(Schema):
    """Filters for `GET /interviews`. The list is ordered by when each
    interview last changed, oldest first, then by id, so paging through it
    while interviews change misses none of those that changed before it
    started."""

    project_id: UUID | None = None
    status: InterviewStatus | None = None
    type: InterviewType = InterviewType.DISTRIBUTED
    #: Only interviews that changed at or after this instant: what a partner
    #: who missed webhooks during an outage asks for. A time without an
    #: offset is read as UTC.
    updated_since: datetime.datetime | None = None


class PartnerKeyPublic(Schema):
    """The key a request was made with: `GET /me`."""

    id: UUID
    name: str
    #: The key's first characters, to tell keys apart.
    prefix: str
    folder_id: UUID
    scopes: list[ApiScope]
    created_at: UtcDateTime
    #: NULL for a key that never expires.
    expires_at: UtcDateTime | None


class PartnerSurveyAnswer(Schema):
    """The survey item a respondent's turn answers."""

    #: `radio`, `checkbox`, `likert`, `likert_grid`, `list`, `ranking`,
    #: `slider`, `number`, `date`, `datetime` or `time`.
    item_type: str
    #: The options offered, in the interview's language and in the order the
    #: respondent saw them. Empty for an item without options.
    options: list[str] = Field(default_factory=list)
    #: What the respondent chose, in order for a ranking or a list. A choice
    #: that is not one of `options` is what they wrote under "Other". Empty for
    #: an item answered by value (a slider, a date) or a grid: read `content`.
    chosen: list[str] = Field(default_factory=list)


class PartnerTurn(Schema):
    """One message of an interview, as the respondent saw it."""

    role: Literal["interviewer", "respondent"]
    #: Plain text. A survey answer is described in words ("1. Price"), not
    #: stored encoding.
    content: str
    created_at: UtcDateTime
    #: The guide section and question the turn belongs to. Compare turns of
    #: different interviews by these: the guide's order can differ between
    #: interviews (shuffling, versions). NULL for a turn outside any question
    #: (the introduction, the closing).
    section_id: UUID | None
    question_id: UUID | None
    #: The question as this interview asked it, in its language.
    question: str | None
    #: The respondent declined to answer; `content` is empty.
    skipped: bool = False
    survey: PartnerSurveyAnswer | None = None


class PartnerTranscriptPublic(Schema):
    interview_id: UUID
    language: LanguageCode
    turns: list[PartnerTurn]


#: The `ErrorCode`s the partner API answers. Not `ErrorCode` itself, which
#: grows with the dashboard: that would change the partner contract every
#: time the dashboard needs a new code.
PartnerErrorCode = Literal[
    "api_key_invalid", "api_key_scope", "rate_limited", "internal"
]


class PartnerError(Schema):
    """Every error the partner API answers but FastAPI's 422. `detail` is a
    sentence for people; `code` is what to branch on, null for errors no
    client needs to tell apart (a 404)."""

    detail: str
    code: PartnerErrorCode | None


class PartnerRateLimitedError(PartnerError):
    """429 `rate_limited`: `retry_after` seconds until the key may make
    another request, the same as the `Retry-After` header."""

    retry_after: int


class ApiKeyScopeError(PartnerError):
    """403 `api_key_scope`: the key is valid but lacks `missing`."""

    missing: list[ApiScope]
