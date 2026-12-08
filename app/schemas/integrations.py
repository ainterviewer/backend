"""The dashboard's management of a folder's partner integrations: API keys
and webhook endpoints (`app/api/dashboard/integrations.py`).

Dashboard models, unlike `partner.py` and `webhooks.py`: what a partner
receives is a contract, how the dashboard manages it is not.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import MISSING, UUID4, Field, computed_field

from ..types import ApiScope, DeliveryStatus, WebhookEvent
from .common import Schema


class ApiKeyCreate(Schema):
    name: str = Field(min_length=1, max_length=200)
    scopes: list[ApiScope] = Field(min_length=1)
    #: Days until the key stops working; null for never.
    expires_in_days: int | None = Field(default=365, ge=1, le=3650)


class ApiKeyPublic(Schema):
    """A key as the dashboard lists it. The key itself is never shown again
    after it is created; `prefix` tells keys apart."""

    id: UUID4
    name: str
    prefix: str
    scopes: list[ApiScope]
    created_at: datetime
    created_by_id: UUID4 | None
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    revoked_reason: str | None


class ApiKeyCreateResponse(ApiKeyPublic):
    #: The key, shown this once: only its hash is stored.
    key: str


class ApiKeyRevokeRequest(Schema):
    reason: str | None = Field(default=None, max_length=500)


class WebhookEndpointCreate(Schema):
    url: str = Field(max_length=2000)
    events: list[WebhookEvent] = Field(
        default_factory=lambda: list(WebhookEvent), min_length=1
    )
    #: Projects of the folder to report on; null for all of them, those added
    #: later included.
    project_ids: list[UUID4] | None = None
    description: str | None = Field(default=None, max_length=500)
    include_tests: bool = False


class WebhookEndpointUpdate(Schema):
    url: str | MISSING = MISSING
    events: list[WebhookEvent] | MISSING = Field(default=MISSING, min_length=1)
    project_ids: list[UUID4] | None | MISSING = MISSING
    description: str | None | MISSING = MISSING
    include_tests: bool | MISSING = MISSING
    #: Turning an endpoint back on starts its failure count afresh.
    enabled: bool | MISSING = MISSING


class WebhookEndpointPublic(Schema):
    id: UUID4
    folder_id: UUID4
    url: str
    events: list[WebhookEvent]
    project_ids: list[UUID4] | None
    description: str | None
    include_tests: bool
    enabled: bool
    created_at: datetime
    created_by_id: UUID4 | None
    #: Failed deliveries in a row; at `auto_disable_after` the endpoint is
    #: disabled and the folder's admins are emailed.
    consecutive_failures: int
    disabled_at: datetime | None
    disabled_reason: str | None
    # Read from the row, never sent: only its last characters are.
    secret: str = Field(exclude=True)

    @computed_field
    @property
    def secret_preview(self) -> str:
        """The signing secret's last four characters, to tell secrets apart."""
        return f"…{self.secret[-4:]}"


class WebhookEndpointCreateResponse(WebhookEndpointPublic):
    #: The signing secret, shown this once.
    secret: str = Field(exclude=False)


class WebhookDeliveryPublic(Schema):
    """One event sent, or being sent, to an endpoint: with the payload, so
    the dashboard shows exactly what the partner received."""

    id: UUID4
    endpoint_id: UUID4
    interview_id: UUID | None
    event: WebhookEvent
    payload: dict[str, Any]
    status: DeliveryStatus
    attempts: int
    next_attempt_at: datetime | None
    last_response_code: int | None
    last_error: str | None
    created_at: datetime
    delivered_at: datetime | None
