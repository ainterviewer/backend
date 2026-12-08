"""What the partner API reads: one folder's interviews, for a key of that
folder.

The folder is the whole of a key's authorisation, so it is fixed when the
repository is made and every query here filters on it. A route cannot forget
it, and an interview of another folder reads as one that does not exist.
"""

import datetime
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import Select, func, select

from ...schemas.common import OffsetParams, PaginatedResponse
from ...schemas.partner import PartnerInterviewParams, PartnerInterviewPublic
from ...types import InterviewType
from ..tables import (
    InterviewTable,
    MessageTable,
    ProjectContentVersionTable,
    ProjectTable,
)
from .base import BaseRepository

#: When an interview last changed, for ordering and `updated_since`: a new
#: one nobody has opened has no `last_updated` yet.
CHANGED_AT = func.coalesce(InterviewTable.last_updated, InterviewTable.created_at)


def interview_select() -> Select:
    """The columns `partner_interview` reads, for any number of interviews."""
    n_messages = (
        select(func.count(MessageTable.id))
        .where(MessageTable.interview_id == InterviewTable.id)
        .scalar_subquery()
    )
    return (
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
    )


def partner_interview(row: Sequence) -> PartnerInterviewPublic:
    """A row of `interview_select` as partners see it."""
    interview, folder_id, major, minor, patch, n_messages = row
    return PartnerInterviewPublic(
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
        n_messages=n_messages,
        participant_id=interview.participant_id,
        external_params=interview.external_params,
    )


class PartnerRepository(BaseRepository):
    def __init__(self, session, folder_id: UUID):
        super().__init__(session)
        self.folder_id = folder_id

    def _in_folder(self, statement: Select) -> Select:
        return statement.where(ProjectTable.folder_id == self.folder_id)

    def list_interviews(
        self, params: PartnerInterviewParams, page: OffsetParams
    ) -> PaginatedResponse[PartnerInterviewPublic]:
        statement = self._in_folder(interview_select()).where(
            InterviewTable.type == params.type
        )
        if params.project_id is not None:
            statement = statement.where(InterviewTable.project_id == params.project_id)
        if params.status is not None:
            statement = statement.where(InterviewTable.status == params.status)
        if params.updated_since is not None:
            since = params.updated_since
            if since.tzinfo is None:
                since = since.replace(tzinfo=datetime.UTC)
            # `coalesce` keeps its arguments' `AppDateTime`, which converts an
            # aware bound to the app wall clock the columns hold.
            statement = statement.where(CHANGED_AT >= since)
        total = self.session.scalar(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        rows = self.session.execute(
            statement.order_by(CHANGED_AT, InterviewTable.id)
            .offset(page.offset)
            .limit(page.limit)
        ).all()
        return PaginatedResponse(
            items=[partner_interview(row) for row in rows], total=total or 0
        )

    def get_interview(self, interview_id: UUID) -> PartnerInterviewPublic | None:
        row = self.session.execute(
            self._in_folder(interview_select()).where(InterviewTable.id == interview_id)
        ).one_or_none()
        return None if row is None else partner_interview(row)

    def transcript(
        self, interview_id: UUID
    ) -> tuple[InterviewTable, list[MessageTable]] | None:
        """The interview, for its guide, and its messages in order."""
        interview = self.session.scalar(
            select(InterviewTable)
            .join(ProjectTable, ProjectTable.id == InterviewTable.project_id)
            .where(InterviewTable.id == interview_id)
            .where(ProjectTable.folder_id == self.folder_id)
        )
        if interview is None:
            return None
        messages = self.session.scalars(
            select(MessageTable)
            .where(MessageTable.interview_id == interview_id)
            .order_by(MessageTable.message_id)
        )
        return interview, list(messages)
