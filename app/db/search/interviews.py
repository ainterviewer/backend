"""Conditions on an interview's own columns, shared by every analysis filter.

An analysis sample's rules and Explore's interview filters ask the same
questions of the same table -- which type, status and language, created when,
on which guide version -- so they are spelled once, here. Each argument left
None does not narrow; an empty list narrows to nothing.
"""

import datetime
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.sql import ColumnElement

from ainterviewer.types import InterviewStatus

from ...types import InterviewType
from ..tables import InterviewTable, ProjectContentVersionTable


def interview_conditions(
    project_id: UUID,
    *,
    types: Sequence[InterviewType] | None = None,
    statuses: Sequence[InterviewStatus] | None = None,
    languages: Sequence[str] | None = None,
    created_from: datetime.datetime | None = None,
    created_to: datetime.datetime | None = None,
    versions: Sequence[int] | None = None,
    participant_id: UUID | None = None,
    interview_ids: Sequence[UUID] | None = None,
) -> list[ColumnElement[bool]]:
    """The project's interviews that match every argument given.

    `versions` are per-project version numbers (`version_no`), matched
    through the version the interview ran.
    """
    conditions: list[ColumnElement[bool]] = [InterviewTable.project_id == project_id]
    if types is not None:
        conditions.append(InterviewTable.type.in_(types))
    if statuses is not None:
        conditions.append(InterviewTable.status.in_(statuses))
    if languages is not None:
        conditions.append(InterviewTable.language.in_(languages))
    if created_from is not None:
        conditions.append(InterviewTable.created_at >= created_from)
    if created_to is not None:
        conditions.append(InterviewTable.created_at <= created_to)
    if versions is not None:
        conditions.append(
            InterviewTable.content_version_id.in_(
                select(ProjectContentVersionTable.id).where(
                    ProjectContentVersionTable.project_id == project_id,
                    ProjectContentVersionTable.version_no.in_(versions),
                )
            )
        )
    if participant_id is not None:
        conditions.append(InterviewTable.participant_id == participant_id)
    if interview_ids is not None:
        conditions.append(InterviewTable.id.in_(interview_ids))
    return conditions
