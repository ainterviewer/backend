"""Webhook endpoints and the delivery outbox.

Deliveries are written by `enqueue`, in the transaction of the status change
they report (`InterviewRepository.update_interview_status`), and sent by the
dispatcher. See docs/plans/webhooks.md.
"""

import logging
import secrets
import uuid
from uuid import UUID

from sqlalchemy import func, select

from ainterviewer.utils import now

from ...schemas.webhooks import WebhookInterviewData, WebhookLinks, WebhookPayload
from ...settings import app_settings
from ...types import InterviewType, WebhookEvent
from ..tables import (
    InterviewTable,
    MessageTable,
    ProjectContentVersionTable,
    ProjectTable,
    WebhookDeliveryTable,
    WebhookEndpointTable,
)
from .base import BaseRepository

logger = logging.getLogger(__name__)


def generate_webhook_secret() -> str:
    """A signing key for a new endpoint, shown to its creator once."""
    return f"whsec_{secrets.token_urlsafe(32)}"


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

    def interview_data(self, interview_id: UUID) -> WebhookInterviewData:
        """The interview as a payload reports it, read as the session sees
        it: within `update_interview_status`, after its write."""
        n_messages = (
            select(func.count(MessageTable.id))
            .where(MessageTable.interview_id == InterviewTable.id)
            .scalar_subquery()
        )
        interview, folder_id, major, minor, patch, n = self.session.execute(
            select(
                InterviewTable,
                ProjectTable.folder_id,
                ProjectContentVersionTable.major,
                ProjectContentVersionTable.minor,
                ProjectContentVersionTable.patch,
                n_messages,
            )
            .join(ProjectTable, ProjectTable.id == InterviewTable.project_id)
            .outerjoin(
                ProjectContentVersionTable,
                ProjectContentVersionTable.id == InterviewTable.content_version_id,
            )
            .where(InterviewTable.id == interview_id)
            # The status write that triggered this ran as a bulk UPDATE, which
            # leaves an InterviewTable already in the session stale.
            .execution_options(populate_existing=True)
        ).one()
        return WebhookInterviewData(
            interview_id=interview.id,
            project_id=interview.project_id,
            folder_id=folder_id,
            type=interview.type,
            status=interview.status,
            end_reason=interview.end_reason,
            language=interview.language,
            content_version=(
                f"{major}.{minor}.{patch}"
                if None not in (major, minor, patch)
                and interview.type == InterviewType.DISTRIBUTED
                else None
            ),
            created_at=interview.created_at,
            started_at=interview.started_at,
            last_updated=interview.last_updated,
            total_time_spent=interview.total_time_spent,
            n_messages=n,
            participant_id=interview.participant_id,
            external_params=interview.external_params,
        )
