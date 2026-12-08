"""Webhook endpoints and the delivery outbox.

Deliveries are written by `enqueue`, in the transaction of the status change
they report (`InterviewRepository.update_interview_status`), and sent by the
dispatcher. See AGENTS.md, "Webhooks and the partner API".
"""

import datetime
import logging
import secrets
import uuid
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, update

from ainterviewer.types import InterviewEndReason, InterviewStatus
from ainterviewer.utils import now

from ...schemas.partner import PartnerInterviewPublic
from ...schemas.webhooks import WebhookLinks, WebhookPayload
from ...settings import app_settings
from ...types import CollaboratorRole, DeliveryStatus, InterviewType, WebhookEvent
from ..tables import (
    CollaboratorTable,
    InterviewTable,
    ProjectTable,
    UserTable,
    WebhookDeliveryTable,
    WebhookEndpointTable,
)
from .base import BaseRepository
from .partner import interview_select, partner_interview

logger = logging.getLogger(__name__)


def generate_webhook_secret() -> str:
    """A signing key for a new endpoint, shown to its creator once."""
    return f"whsec_{secrets.token_urlsafe(32)}"


#: The ids an endpoint's test deliveries describe: obviously not real.
TEST_INTERVIEW_ID = UUID("00000000-0000-4000-8000-000000000001")
TEST_PROJECT_ID = UUID("00000000-0000-4000-8000-000000000002")


@dataclass(frozen=True)
class ClaimedDelivery:
    """A delivery a dispatcher has claimed, with what it needs to send it."""

    id: UUID
    endpoint_id: UUID
    url: str
    secret: str
    event: WebhookEvent
    payload: dict[str, Any]
    attempts: int


def interview_links(interview_id: UUID) -> WebhookLinks:
    base = f"{app_settings.app.public_url.rstrip('/')}/api/v1/interviews/{interview_id}"
    return WebhookLinks(interview=base, transcript=f"{base}/transcript")


class WebhookRepository(BaseRepository):
    """Webhook endpoints, and the deliveries waiting to be sent to them."""

    # ==================== Endpoints ====================

    def create_endpoint(
        self,
        folder_id: UUID,
        url: str,
        events: list[WebhookEvent],
        *,
        project_ids: list[UUID] | None = None,
        description: str | None = None,
        include_tests: bool = False,
        created_by_id: UUID | None = None,
        secret: str | None = None,
    ) -> WebhookEndpointTable:
        endpoint = WebhookEndpointTable(
            folder_id=folder_id,
            url=url,
            secret=secret or generate_webhook_secret(),
            events=list(events),
            project_ids=project_ids,
            description=description,
            include_tests=include_tests,
            created_by_id=created_by_id,
        )
        self.session.add(endpoint)
        self.session.commit()
        return endpoint

    def get_endpoint(
        self, folder_id: UUID, endpoint_id: UUID
    ) -> WebhookEndpointTable | None:
        """The endpoint, if it is one of the folder's."""
        return self.session.scalar(
            select(WebhookEndpointTable).where(
                WebhookEndpointTable.id == endpoint_id,
                WebhookEndpointTable.folder_id == folder_id,
            )
        )

    def set_enabled(
        self, endpoint_id: UUID, enabled: bool, reason: str | None = None
    ) -> WebhookEndpointTable:
        """Enable or disable an endpoint. Enabling starts its failure count
        afresh; pending deliveries still within their retries then go out."""
        endpoint = self.session.get_one(WebhookEndpointTable, endpoint_id)
        self._set_enabled(endpoint, enabled, reason)
        self.session.commit()
        return endpoint

    def _set_enabled(
        self, endpoint: WebhookEndpointTable, enabled: bool, reason: str | None
    ) -> None:
        if enabled == endpoint.enabled:
            return
        endpoint.enabled = enabled
        if enabled:
            endpoint.consecutive_failures = 0
            endpoint.disabled_at = None
            endpoint.disabled_reason = None
        else:
            endpoint.disabled_at = now()
            endpoint.disabled_reason = reason

    def update_endpoint(
        self, endpoint: WebhookEndpointTable, values: dict[str, Any]
    ) -> WebhookEndpointTable:
        """Write a PATCH's fields. `enabled` goes through the same path as
        `set_enabled`, so turning an endpoint back on resets its failures."""
        values = dict(values)
        if "enabled" in values:
            self._set_enabled(
                endpoint, values.pop("enabled"), "Disabled by a folder admin"
            )
        for name, value in values.items():
            setattr(endpoint, name, value)
        self.session.commit()
        return endpoint

    def delete_endpoint(self, endpoint: WebhookEndpointTable) -> None:
        """Delete an endpoint and, by cascade, its deliveries."""
        self.session.delete(endpoint)
        self.session.commit()

    def projects_outside(self, folder_id: UUID, project_ids: list[UUID]) -> list[UUID]:
        """Those of `project_ids` that are not projects of the folder."""
        inside = set(
            self.session.scalars(
                select(ProjectTable.id).where(
                    ProjectTable.folder_id == folder_id,
                    ProjectTable.id.in_(project_ids),
                )
            )
        )
        return [project_id for project_id in project_ids if project_id not in inside]

    def list_endpoints(self, folder_id: UUID) -> list[WebhookEndpointTable]:
        return list(
            self.session.scalars(
                select(WebhookEndpointTable)
                .where(WebhookEndpointTable.folder_id == folder_id)
                .order_by(WebhookEndpointTable.created_at)
            )
        )

    def list_deliveries(
        self, endpoint_id: UUID, *, limit: int = 50, offset: int = 0
    ) -> list[WebhookDeliveryTable]:
        return list(
            self.session.scalars(
                select(WebhookDeliveryTable)
                .where(WebhookDeliveryTable.endpoint_id == endpoint_id)
                .order_by(WebhookDeliveryTable.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        )

    def count_deliveries(self, endpoint_id: UUID) -> int:
        return (
            self.session.scalar(
                select(func.count(WebhookDeliveryTable.id)).where(
                    WebhookDeliveryTable.endpoint_id == endpoint_id
                )
            )
            or 0
        )

    def get_delivery(
        self, endpoint_id: UUID, delivery_id: UUID
    ) -> WebhookDeliveryTable | None:
        return self.session.scalar(
            select(WebhookDeliveryTable).where(
                WebhookDeliveryTable.id == delivery_id,
                WebhookDeliveryTable.endpoint_id == endpoint_id,
            )
        )

    def retry_delivery(self, delivery: WebhookDeliveryTable) -> WebhookDeliveryTable:
        """Send a failed delivery again, from its first attempt: its payload
        is what was true when it was queued, as on every retry."""
        if delivery.status != DeliveryStatus.FAILED:
            raise ValueError("Only a failed delivery can be retried")
        delivery.status = DeliveryStatus.PENDING
        delivery.attempts = 0
        delivery.next_attempt_at = now()
        delivery.claimed_at = None
        self.session.commit()
        return delivery

    # ==================== Enqueueing ====================

    def enqueue(self, event: WebhookEvent, interview_id: UUID) -> int:
        """Add a delivery of `event` about the interview for every endpoint
        that wants it, to the session's transaction; the caller commits.

        Returns how many were added. Never raises: a webhook must never break
        an interview, so a failure is logged and nothing is added. Everything
        that can fail happens before the first row is added, so a failure
        leaves the caller's transaction as it was.
        """
        try:
            rows = self._deliveries(event, interview_id)
        except Exception:
            logger.exception(
                "Could not enqueue %s for interview %s", event, interview_id
            )
            return 0
        self.session.add_all(rows)
        return len(rows)

    def _deliveries(
        self, event: WebhookEvent, interview_id: UUID
    ) -> list[WebhookDeliveryTable]:
        target = self.session.execute(
            select(InterviewTable.type, ProjectTable.id, ProjectTable.folder_id)
            .join(ProjectTable, ProjectTable.id == InterviewTable.project_id)
            .where(InterviewTable.id == interview_id)
        ).one_or_none()
        if target is None:
            return []
        interview_type, project_id, folder_id = target
        if interview_type == InterviewType.SYNTHETIC_TEST:
            return []

        endpoints = [
            endpoint
            for endpoint in self.session.scalars(
                select(WebhookEndpointTable).where(
                    WebhookEndpointTable.folder_id == folder_id,
                    WebhookEndpointTable.enabled.is_(True),
                )
            )
            if event in endpoint.events
            and (endpoint.project_ids is None or project_id in endpoint.project_ids)
            and (
                interview_type == InterviewType.DISTRIBUTED
                or (
                    interview_type == InterviewType.MANUAL_TEST
                    and endpoint.include_tests
                )
            )
        ]
        if not endpoints:
            return []

        data = self.interview_data(interview_id)
        created_at = now()
        rows = []
        for endpoint in endpoints:
            delivery_id = uuid.uuid4()
            payload = WebhookPayload(
                id=delivery_id,
                event=event,
                created_at=created_at,
                data=data,
                links=interview_links(interview_id),
            )
            rows.append(
                WebhookDeliveryTable(
                    id=delivery_id,
                    endpoint_id=endpoint.id,
                    interview_id=interview_id,
                    event=event,
                    payload=payload.model_dump(mode="json"),
                    created_at=created_at,
                    next_attempt_at=created_at,
                )
            )
        return rows

    def interview_data(self, interview_id: UUID) -> PartnerInterviewPublic:
        """The interview as a payload reports it, read as the session sees
        it: within `update_interview_status`, after its write."""
        row = self.session.execute(
            interview_select()
            .where(InterviewTable.id == interview_id)
            # The status write that triggered this ran as a bulk UPDATE, which
            # leaves an InterviewTable already in the session stale.
            .execution_options(populate_existing=True)
        ).one()
        return partner_interview(row)

    def enqueue_test(self, endpoint_id: UUID) -> UUID:
        """Queue an `interview.completed` about an interview that does not
        exist, so a partner can check their signature verification before a
        real study. Like every delivery, it goes out only while the endpoint
        is enabled."""
        endpoint = self.session.get_one(WebhookEndpointTable, endpoint_id)
        created_at = now()
        delivery_id = uuid.uuid4()
        payload = WebhookPayload(
            id=delivery_id,
            event=WebhookEvent.INTERVIEW_COMPLETED,
            created_at=created_at,
            data=PartnerInterviewPublic(
                interview_id=TEST_INTERVIEW_ID,
                project_id=TEST_PROJECT_ID,
                folder_id=endpoint.folder_id,
                type=InterviewType.MANUAL_TEST,
                status=InterviewStatus.COMPLETED,
                end_reason=InterviewEndReason.FINISHED,
                language="EN",
                content_version=None,
                created_at=created_at,
                started_at=created_at,
                last_updated=created_at,
                total_time_spent=0,
                n_messages=0,
                participant_id=None,
                external_params={"test": True},
            ),
            links=interview_links(TEST_INTERVIEW_ID),
        )
        self.session.add(
            WebhookDeliveryTable(
                id=delivery_id,
                endpoint_id=endpoint.id,
                event=WebhookEvent.INTERVIEW_COMPLETED,
                payload=payload.model_dump(mode="json"),
                created_at=created_at,
                next_attempt_at=created_at,
            )
        )
        self.session.commit()
        return delivery_id

    # ==================== Dispatching ====================

    def recover_stale(self, lease: datetime.timedelta) -> int:
        """Return deliveries claimed longer than `lease` ago to the queue:
        their dispatcher died, or was stopped, mid-send. The attempt is not
        counted; the partner may get the event twice, which they dedupe."""
        result = self.session.execute(
            update(WebhookDeliveryTable)
            .where(
                WebhookDeliveryTable.status == DeliveryStatus.IN_FLIGHT,
                WebhookDeliveryTable.claimed_at < now() - lease,
            )
            .values(status=DeliveryStatus.PENDING, claimed_at=None)
        )
        self.session.commit()
        return result.rowcount  # ty:ignore[missing-attribute]

    def claim_due(self, limit: int) -> list[ClaimedDelivery]:
        """Claim up to `limit` deliveries that are due, for enabled endpoints.

        One conditional UPDATE: a row another process claimed in between no
        longer matches `status = pending`, so two dispatchers never send the
        same delivery, on SQLite as on Postgres.
        """
        at = now()
        due = (
            select(WebhookDeliveryTable.id)
            .join(WebhookEndpointTable)
            .where(
                WebhookDeliveryTable.status == DeliveryStatus.PENDING,
                WebhookDeliveryTable.next_attempt_at <= at,
                WebhookEndpointTable.enabled.is_(True),
            )
            .order_by(WebhookDeliveryTable.next_attempt_at)
            .limit(limit)
        )
        claimed = list(
            self.session.scalars(
                update(WebhookDeliveryTable)
                .where(
                    WebhookDeliveryTable.id.in_(due.scalar_subquery()),
                    WebhookDeliveryTable.status == DeliveryStatus.PENDING,
                )
                .values(status=DeliveryStatus.IN_FLIGHT, claimed_at=at)
                .returning(WebhookDeliveryTable.id)
            )
        )
        self.session.commit()
        if not claimed:
            return []
        rows = self.session.execute(
            select(WebhookDeliveryTable, WebhookEndpointTable)
            .join(WebhookEndpointTable)
            .where(WebhookDeliveryTable.id.in_(claimed))
            .order_by(WebhookDeliveryTable.next_attempt_at)
        ).all()
        return [
            ClaimedDelivery(
                id=delivery.id,
                endpoint_id=endpoint.id,
                url=endpoint.url,
                secret=endpoint.secret,
                event=delivery.event,
                payload=delivery.payload,
                attempts=delivery.attempts,
            )
            for delivery, endpoint in rows
        ]

    def record_success(self, delivery_id: UUID, response_code: int) -> None:
        delivery = self.session.get_one(WebhookDeliveryTable, delivery_id)
        delivery.status = DeliveryStatus.SUCCEEDED
        delivery.attempts += 1
        delivery.last_response_code = response_code
        delivery.last_error = None
        delivery.claimed_at = None
        delivery.delivered_at = now()
        delivery.endpoint.consecutive_failures = 0
        self.session.commit()

    def record_retry(
        self,
        delivery_id: UUID,
        next_attempt_at: datetime.datetime,
        *,
        response_code: int | None,
        error: str,
    ) -> None:
        delivery = self.session.get_one(WebhookDeliveryTable, delivery_id)
        delivery.status = DeliveryStatus.PENDING
        delivery.attempts += 1
        delivery.next_attempt_at = next_attempt_at
        delivery.last_response_code = response_code
        delivery.last_error = _truncate(error)
        delivery.claimed_at = None
        self.session.commit()

    def record_failure(
        self,
        delivery_id: UUID,
        *,
        response_code: int | None,
        error: str,
        disable_after: int,
    ) -> WebhookEndpointTable | None:
        """Give up on a delivery. Returns its endpoint if this failure is the
        one that disabled it, so its folder's admins can be told."""
        delivery = self.session.get_one(WebhookDeliveryTable, delivery_id)
        delivery.status = DeliveryStatus.FAILED
        delivery.attempts += 1
        delivery.last_response_code = response_code
        delivery.last_error = _truncate(error)
        delivery.claimed_at = None
        endpoint = delivery.endpoint
        endpoint.consecutive_failures += 1
        disabled = endpoint.enabled and endpoint.consecutive_failures >= disable_after
        if disabled:
            endpoint.enabled = False
            endpoint.disabled_at = now()
            endpoint.disabled_reason = (
                f"{endpoint.consecutive_failures} deliveries in a row failed; "
                f"the last: {_truncate(error, 200)}"
            )
        self.session.commit()
        return endpoint if disabled else None

    def folder_admins(self, folder_id: UUID) -> list[tuple[str, str]]:
        """The folder's admins, as (email, first name)."""
        return [
            (email, first_name)
            for email, first_name in self.session.execute(
                select(UserTable.email, UserTable.first_name)
                .join(CollaboratorTable, CollaboratorTable.user_id == UserTable.id)
                .where(
                    CollaboratorTable.folder_id == folder_id,
                    CollaboratorTable.role == CollaboratorRole.ADMIN,
                )
            )
        ]

    def sweep_abandoned(self, idle_for: datetime.timedelta, limit: int = 500) -> int:
        """Report started interviews nobody has touched for `idle_for` as
        abandoned, each at most once (`abandoned_notified_at`), whether or not
        any endpoint wants it, so an endpoint added later is not sent a
        backlog. Returns how many were stamped."""
        at = now()
        ids = list(
            self.session.scalars(
                select(InterviewTable.id)
                .where(
                    InterviewTable.started_at.is_not(None),
                    InterviewTable.abandoned_notified_at.is_(None),
                    # Not ACTIVE: someone is connected. The boot sweep turns
                    # an ACTIVE left by a crash INACTIVE.
                    InterviewTable.status == InterviewStatus.INACTIVE,
                    InterviewTable.type != InterviewType.SYNTHETIC_TEST,
                    func.coalesce(
                        InterviewTable.last_updated, InterviewTable.started_at
                    )
                    < at - idle_for,
                )
                .limit(limit)
            )
        )
        for interview_id in ids:
            self.enqueue(WebhookEvent.INTERVIEW_ABANDONED, interview_id)
        if ids:
            self.session.execute(
                update(InterviewTable)
                .where(InterviewTable.id.in_(ids))
                # Stamping it is not a change to the interview: keep
                # `last_updated`, which `onupdate` would otherwise bump.
                .values(
                    abandoned_notified_at=at,
                    last_updated=InterviewTable.last_updated,
                )
            )
        self.session.commit()
        return len(ids)

    def prune(self, older_than: datetime.timedelta) -> int:
        """Delete deliveries older than `older_than` that are not being
        sent: their payloads hold respondents' link parameters."""
        result = self.session.execute(
            delete(WebhookDeliveryTable).where(
                WebhookDeliveryTable.created_at < now() - older_than,
                WebhookDeliveryTable.status != DeliveryStatus.IN_FLIGHT,
            )
        )
        self.session.commit()
        return result.rowcount  # ty:ignore[missing-attribute]


def _truncate(text: str, limit: int = 1000) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
