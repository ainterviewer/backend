"""Webhooks: what a partner's endpoint is sent.

These models are a contract with partners, not with the dashboard: change
them by adding fields, never by renaming or reshaping one. Nothing here may
carry what a respondent said -- the payload says *when*, and the partner API,
behind a key, says *what* (docs/plans/webhooks.md).
"""

from __future__ import annotations

import datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import AfterValidator

from ainterviewer.types import InterviewEndReason, InterviewStatus, LanguageCode

from ..types import InterviewType, WebhookEvent
from ..utils import as_aware
from .common import Schema


def _utc(value: datetime.datetime) -> datetime.datetime:
    # Stored times are app wall clock (`AppDateTime`); a partner gets UTC.
    return as_aware(value).astimezone(datetime.UTC)


UtcDateTime = Annotated[datetime.datetime, AfterValidator(_utc)]


class WebhookInterviewData(Schema):
    """The interview an event is about, as it was when the event happened."""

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
    #: respondent id, which is how they match the event to their records.
    external_params: dict[str, Any] | None


class WebhookLinks(Schema):
    """Where the partner API serves the interview, with a key."""

    interview: str
    transcript: str


class WebhookPayload(Schema):
    """The body of one delivery."""

    #: The delivery's id: the same on every retry, so a consumer dedupes on it.
    id: UUID
    event: WebhookEvent
    created_at: UtcDateTime
    data: WebhookInterviewData
    links: WebhookLinks
