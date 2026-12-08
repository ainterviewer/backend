"""Webhooks: what a partner's endpoint is sent.

These models are a contract with partners, not with the dashboard: change
them by adding fields, never by renaming or reshaping one. Nothing here may
carry what a respondent said -- the payload says *when*, and the partner API,
behind a key, says *what* (AGENTS.md, "Webhooks and the partner API").
"""

from __future__ import annotations

from uuid import UUID

from ..types import WebhookEvent
from .common import Schema
from .partner import PartnerInterviewPublic, UtcDateTime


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
    #: The interview as `GET /api/v1/interviews/{id}` returns it, as it was
    #: when the event happened.
    data: PartnerInterviewPublic
    links: WebhookLinks
