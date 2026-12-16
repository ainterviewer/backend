"""Conditions on an interview's own columns, shared by every analysis filter.

An analysis sample's rules and Explore's interview filters ask the same
questions of the same table -- which type, status and language, created when,
on which guide version -- so they are spelled once, here. Each argument left
None does not narrow; an empty list narrows to nothing.
"""

import datetime
from collections.abc import Hashable, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import Select, or_, select
from sqlalchemy.sql import ColumnElement

from ainterviewer.types import InterviewStatus

from ...types import InterviewType
from ..tables import InterviewTable, ProjectContentVersionTable


@dataclass(frozen=True)
class InterviewScope:
    """A set of interviews, as a select of their ids, and a key naming it.

    An analysis sample resolved for one request. The select is composed into
    the queries that need it rather than run; `key` -- the sample's id and
    revision -- is what a per-request cache of work done over the scope is
    keyed on, since a select cannot be compared.
    """

    key: Hashable
    ids: Select = field(compare=False, hash=False)


def interview_conditions(
    project_id: UUID,
    *,
    types: Sequence[InterviewType] | None = None,
    statuses: Sequence[InterviewStatus] | None = None,
    languages: Sequence[str] | None = None,
    created_from: datetime.datetime | None = None,
    created_before: datetime.datetime | None = None,
    versions: Sequence[int | None] | None = None,
) -> list[ColumnElement[bool]]:
    """The project's interviews that match every argument given.

    `versions` are per-project version numbers (`version_no`), matched
    through the version the interview ran; `None` among them matches the
    interviews that ran none, from before content versions existed.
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
    if created_before is not None:
        conditions.append(InterviewTable.created_at < created_before)
    if versions is not None:
        ran = InterviewTable.content_version_id.in_(
            select(ProjectContentVersionTable.id).where(
                ProjectContentVersionTable.project_id == project_id,
                ProjectContentVersionTable.version_no.in_(
                    [no for no in versions if no is not None]
                ),
            )
        )
        conditions.append(
            or_(ran, InterviewTable.content_version_id.is_(None))
            if None in versions
            else ran
        )
    return conditions
