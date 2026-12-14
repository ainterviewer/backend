import datetime
import json
import logging
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import UUID4
from sqlalchemy import (
    String,
    and_,
    case,
    cast,
    delete,
    exists,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql.elements import ColumnElement

from ainterviewer.interfaces import SecurityIntervention, SecurityOverride
from ainterviewer.interview_guides import (
    Audio,
    Image,
    InterviewGuide,
    SurveyItem,
    Video,
)
from ainterviewer.types import (
    Feedback,
    InterviewEndReason,
    Interviewer,
    InterviewStatus,
    MessageRole,
    MessageType,
)
from ainterviewer.utils import now

from ...schemas.interviews import (
    AnswerInputEventCreate,
    AnswerInputEventPublic,
    InterviewBase,
    IntervieweeCreate,
    IntervieweePublic,
    InterviewPublic,
    InterviewSummaryPublic,
    MessagePublic,
    RedirectFrame,
)
from ...schemas.reports import MessageReportCreate, MessageReportPublic
from ...types import (
    InterviewType,
    ReportSource,
    SafetyFlag,
    WebhookEvent,
    render_redirect_url,
)
from ...utils import as_aware
from ..tables import (
    AnswerInputEventTable,
    CodingTable,
    IntervieweeTable,
    InterviewResumeTokenTable,
    InterviewTable,
    MessageCommentTable,
    MessageReportTable,
    MessageTable,
    ParticipantTable,
    PlatformReleaseTable,
    ProjectContentVersionTable,
    ProjectParticipantTable,
    ProjectTable,
    TaskTable,
    TestRunTable,
    TestSetupTable,
)
from ..utils import is_foreign_key_violation
from .base import BaseRepository
from .errors import InterviewGoneError, ResumeTokenError
from .webhook import WebhookRepository

logger = logging.getLogger(__name__)


def _status_event(
    previous: InterviewStatus,
    started_at: datetime.datetime | None,
    status: InterviewStatus | None,
) -> WebhookEvent | None:
    """The webhook event a status write reports, if any."""
    if status == InterviewStatus.ACTIVE and started_at is None:
        return WebhookEvent.INTERVIEW_STARTED
    if status == InterviewStatus.COMPLETED and previous != InterviewStatus.COMPLETED:
        return WebhookEvent.INTERVIEW_COMPLETED
    return None


#: The task the library writes for every safety assessment, its `reason` the
#: decision that triggered (NULL when none did) and its `response` the whole
#: assessment, one `{reasoning, probability}` per decision.
SECURITY_TASK = "assess_security"


def _evaluation(response: str | None, decision: str) -> dict:
    """One decision's `{reasoning, probability}` out of an assessment, or {}
    when the stored response cannot be read."""
    try:
        evaluation = json.loads(response or "").get(decision)
    except (ValueError, AttributeError):
        return {}
    return evaluation if isinstance(evaluation, dict) else {}


SORTABLE_INTERVIEW_COLUMNS = frozenset(
    {
        "created_at",
        "last_updated",
        "status",
        "language",
        "type",
        "n_messages",
        "test_name",
        "pid",
        "n_reports",
        "n_interventions",
        "version_no",
    }
)
"""Columns `get_interviews` will sort by.

The list API validates against this before calling, so a header the client
should not have offered is rejected as a bad request rather than raised as a
ValueError from the repository.
"""


class InterviewRepository(BaseRepository):
    """Repository for Interview, Message, and Task operations."""

    # ==================== Interview Methods ====================
    def change_active_to_inactive(self):
        # A raw UPDATE, deliberately not `update_interview_status`: going
        # through it would report every interview live at the last shutdown
        # to its webhooks on every boot. Whatever replaces this sweep must
        # bypass the webhooks the same way.
        self.session.execute(
            update(InterviewTable)
            .where(InterviewTable.status == InterviewStatus.ACTIVE)
            .values(status=InterviewStatus.INACTIVE)
        )
        self.session.commit()

    def create_interview(
        self,
        project_id: UUID4,
        interview_guide: InterviewGuide,
        interview_type: InterviewType,
        interviewer: Interviewer = Interviewer.AI,
        **kwargs,
    ) -> InterviewPublic:
        platform_version = self.session.execute(
            select(PlatformReleaseTable.platform_release_version)
            .order_by(PlatformReleaseTable.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        interview = InterviewTable(
            project_id=project_id,
            interview_guide=interview_guide,
            type=interview_type,
            interviewer=interviewer,
            platform_version=platform_version,
            **kwargs,
        )

        self.session.add(interview)
        self.session.commit()
        self.session.refresh(interview)
        # The interview was just created, so its transcript is empty by
        # construction. Mark the collection loaded rather than letting
        # InterviewPublic's `messages` field trigger a query for it.
        set_committed_value(interview, "messages", [])

        return InterviewPublic.model_validate(interview)

    def get_interview_guide(
        self, project_id: UUID4, interview_id: UUID4
    ) -> InterviewGuide | None:
        """The interview's own rendered guide, without loading the rest of
        it. Raises NoResultFound."""
        statement = select(InterviewTable.interview_guide).where(
            InterviewTable.project_id == project_id,
            InterviewTable.id == interview_id,
        )
        return self.session.execute(statement).scalar_one()

    def update_interview_guide(
        self,
        project_id: UUID4,
        interview_id: UUID4,
        interview_guide: InterviewGuide,
    ):
        statement = (
            update(InterviewTable)
            .where(
                InterviewTable.project_id == project_id,
                InterviewTable.id == interview_id,
            )
            .values(interview_guide=interview_guide)
        )

        self.session.execute(statement)
        self.session.commit()

    def get_project_interview_ids(self, project_ids: Iterable[UUID4]) -> list[UUID]:
        """Every interview of `project_ids`: what deleting them takes with
        it, for removing the interviews' files once the rows are gone."""
        statement = select(InterviewTable.id).where(
            InterviewTable.project_id.in_(list(project_ids))
        )
        return list(self.session.execute(statement).scalars())

    def delete_interviews(
        self,
        project_id: UUID4,
        interview_ids: list[UUID4],
    ) -> list[UUID]:
        """Delete those of `interview_ids` that are `project_id`'s, and
        return their ids: ids of other projects' interviews are ignored, so
        what was deleted is not simply what was asked for."""
        statement = select(ProjectTable).where(
            ProjectTable.id == project_id,
        )
        self.session.execute(statement).scalar_one()
        deleted = list(
            self.session.scalars(
                delete(InterviewTable)
                .where(
                    InterviewTable.project_id == project_id,
                    InterviewTable.id.in_(interview_ids),
                )
                .returning(InterviewTable.id)
            )
        )
        self.session.commit()
        return deleted

    @staticmethod
    def _n_reports_column():
        """How many messages in this interview were flagged for review, by the
        respondent or by the safety check.

        A correlated count rather than a join: joining the reports would
        multiply the interview row by them, and the list is a page of
        interviews. Mirrors `InterviewTable.n_messages`.
        """
        return (
            select(func.count(MessageReportTable.id))
            .where(MessageReportTable.interview_id == InterviewTable.id)
            .scalar_subquery()
            .label("n_reports")
        )

    @staticmethod
    def _intervened(message=MessageTable):
        """Whether a message is a safety-check intervention.

        Both NULLs count as none: rows from before the column existed hold SQL
        NULL, and the app's writes hold JSON ``null`` -- `PydanticJSONB` binds
        None, and the JSON type serializes it.
        """
        return and_(
            message.security_intervention.is_not(None),
            cast(message.security_intervention, String) != "null",
        )

    @classmethod
    def _n_interventions_column(cls):
        """How many times the safety check intervened in this interview.

        Counted off the messages rather than the review flags, which only
        distributed interviews get: this is what the test results show.
        """
        return (
            select(func.count(MessageTable.id))
            .where(MessageTable.interview_id == InterviewTable.id, cls._intervened())
            .scalar_subquery()
            .label("n_interventions")
        )

    @classmethod
    def _has_intervention(cls):
        return (
            select(MessageTable.id)
            .where(MessageTable.interview_id == InterviewTable.id, cls._intervened())
            .exists()
        )

    @staticmethod
    def _test_name_column():
        """Mirrors InterviewTable.test_name: only synthetic test runs carry one."""
        return case(
            (
                InterviewTable.type == InterviewType.SYNTHETIC_TEST,
                TestSetupTable.name,
            ),
            else_=None,
        ).label("test_name")

    @staticmethod
    def _join_filter_sources(statement):
        """Join everything a filter, sort or selected column reaches through.

        test_name comes from the test run and pid from the participant, and
        both are searchable; the guide version is filtered and sorted on. Every statement built from `_interview_filters`
        needs these joins, not just the one selecting rows: a search on the
        test name or pid is a condition like any other, and the count and
        facet queries apply it too. All outer joins -- an interview has a test
        run or a participant, never both, and often neither.
        """
        return (
            statement.outerjoin(
                TestRunTable, InterviewTable.test_run_id == TestRunTable.id
            )
            .outerjoin(TestSetupTable, TestRunTable.test_setup_id == TestSetupTable.id)
            .outerjoin(
                ProjectParticipantTable,
                InterviewTable.participant_id == ProjectParticipantTable.id,
            )
            .outerjoin(
                ParticipantTable,
                ProjectParticipantTable.participant_id == ParticipantTable.id,
            )
            .outerjoin(
                ProjectContentVersionTable,
                InterviewTable.content_version_id == ProjectContentVersionTable.id,
            )
        )

    @classmethod
    def _interview_filters(
        cls,
        project_id: UUID4,
        interview_types: list[InterviewType] | None = None,
        selected_types: list[InterviewType] | None = None,
        statuses: list[InterviewStatus] | None = None,
        languages: list[str] | None = None,
        created_from: datetime.datetime | None = None,
        created_to: datetime.datetime | None = None,
        completed: bool | None = None,
        search: str | None = None,
        pid: str | None = None,
        reported: bool | None = None,
        intervened: bool | None = None,
        versions: list[int] | None = None,
    ) -> dict[str, ColumnElement[bool]]:
        """The active filters, keyed by the facet each one belongs to.

        Keyed rather than listed because a facet's own selection must be left
        out when counting that facet: with it applied, every unselected value
        would report zero and the dropdown could never be widened.

        `interview_types` and `selected_types` both constrain the type column
        but are not interchangeable. The first is the scope of the list -- the
        interviews page shows distributed interviews, the test results page
        shows test runs -- and holds for the facet counts too, or the results
        page would offer a `distributed` option that its own list can never
        contain. The second is what the user picked inside that scope, and is
        dropped when counting the type facet like any other selection.
        """
        filters: dict[str, ColumnElement[bool]] = {
            "project": InterviewTable.project_id == project_id,
        }

        if interview_types:
            filters["scope"] = InterviewTable.type.in_(interview_types)

        if selected_types:
            filters["type"] = InterviewTable.type.in_(selected_types)

        if statuses:
            filters["status"] = InterviewTable.status.in_(statuses)

        if languages:
            # Stored upper-cased by LanguageType; normalise so a lower-case
            # query param still matches.
            filters["language"] = InterviewTable.language.in_(
                [language.upper() for language in languages]
            )

        if created_from is not None:
            filters["created_from"] = InterviewTable.created_at >= created_from

        if created_to is not None:
            filters["created_to"] = InterviewTable.created_at <= created_to

        if completed is not None:
            filters["completed"] = (
                InterviewTable.status == InterviewStatus.COMPLETED
                if completed
                else InterviewTable.status != InterviewStatus.COMPLETED
            )

        if pid:
            # An exact match, not a search: this is the "show me this
            # participant's interviews" link from the participants table.
            filters["pid"] = ParticipantTable.pid == pid

        if reported is not None:
            # EXISTS rather than comparing a count: an interview either has a
            # reported question or it does not, and the database can stop at
            # the first one it finds.
            has_report = (
                select(MessageReportTable.id)
                .where(MessageReportTable.interview_id == InterviewTable.id)
                .exists()
            )
            filters["reported"] = has_report if reported else ~has_report

        if intervened is not None:
            has_intervention = cls._has_intervention()
            filters["intervened"] = (
                has_intervention if intervened else ~has_intervention
            )

        if versions:
            # By the per-project number the table shows, not the row id.
            filters["version"] = ProjectContentVersionTable.version_no.in_(versions)

        if search and (term := search.strip()):
            pattern = f"%{term}%"
            filters["search"] = or_(
                # Ids are what the list actually shows, so they are what a
                # search has to match; cast because the column is a UUID on
                # Postgres. ilike() degrades to lower(x) LIKE lower(y) on
                # SQLite, which has no ILIKE.
                cast(InterviewTable.id, String).ilike(pattern),
                TestSetupTable.name.ilike(pattern),
                ParticipantTable.pid.ilike(pattern),
            )

        return filters

    @classmethod
    def _summary_statement(cls, test_name, pid_column, n_reports, n_interventions):
        """The columns of an `InterviewSummaryPublic`, joined but unfiltered.

        Takes the computed columns rather than building them, because
        `get_interviews` sorts by the same expressions.
        """
        version = ProjectContentVersionTable
        semver = (
            cast(version.major, String)
            + "."
            + cast(version.minor, String)
            + "."
            + cast(version.patch, String)
        )
        return cls._join_filter_sources(
            select(
                InterviewTable.id,
                InterviewTable.language,
                InterviewTable.interviewer,
                InterviewTable.status,
                InterviewTable.type,
                InterviewTable.created_at,
                InterviewTable.last_updated,
                InterviewTable.total_time_spent,
                InterviewTable.n_messages.label("n_messages"),
                InterviewTable.start_question_id,
                InterviewTable.via_share_link,
                InterviewTable.redirects_on_completion,
                test_name,
                pid_column,
                n_reports,
                n_interventions,
                version.version_no,
                # NULL unless all three parts are, i.e. on non-publish kinds.
                semver.label("semver"),
                version.label.label("version_label"),
            )
        )

    def get_interview_summaries(
        self, project_id: UUID4, interview_ids: Sequence[UUID4]
    ) -> dict[UUID4, InterviewSummaryPublic]:
        """The list rows for these interviews, keyed by id.

        Ids from another project, or of deleted interviews, are left out.
        """
        if not interview_ids:
            return {}
        statement = self._summary_statement(
            self._test_name_column(),
            ParticipantTable.pid.label("pid"),
            self._n_reports_column(),
            self._n_interventions_column(),
        ).where(
            InterviewTable.project_id == project_id,
            InterviewTable.id.in_(interview_ids),
        )
        return {
            row.id: InterviewSummaryPublic.model_validate(row._mapping)
            for row in self.session.execute(statement).all()
        }

    def get_interviews(
        self,
        project_id: UUID4,
        offset: int | None = None,
        limit: int | None = None,
        sorting_column: str = "created_at",
        sorting_order: Literal["desc", "asc"] = "desc",
        interview_types: list[InterviewType] | None = None,
        selected_types: list[InterviewType] | None = None,
        statuses: list[InterviewStatus] | None = None,
        languages: list[str] | None = None,
        created_from: datetime.datetime | None = None,
        created_to: datetime.datetime | None = None,
        completed: bool | None = None,
        search: str | None = None,
        pid: str | None = None,
        reported: bool | None = None,
        intervened: bool | None = None,
        versions: list[int] | None = None,
    ) -> tuple[Sequence[InterviewSummaryPublic], int]:
        """One page of interview summaries, plus the total matching count.

        Selects columns rather than ORM objects on purpose. Returning
        InterviewTable instances would make Pydantic read every field the
        model declares, and `messages` alone pulled the full transcript of
        every interview on the page (plus a query per message for its
        codings). `n_messages` and `test_name` are computed in SQL here
        instead of by walking relationships.
        """
        if sorting_column not in SORTABLE_INTERVIEW_COLUMNS:
            raise ValueError(f"Invalid sort column: {sorting_column}")

        test_name = self._test_name_column()
        pid_column = ParticipantTable.pid.label("pid")
        n_reports = self._n_reports_column()
        n_interventions = self._n_interventions_column()

        if sorting_column == "last_updated":
            # Interviews written before last_updated was maintained still have
            # NULL, and NULL ordering differs between SQLite and Postgres.
            # Matches ProjectParticipantTable.latest_interview_at.
            _sorting_col = func.coalesce(
                InterviewTable.last_updated, InterviewTable.created_at
            )
        elif sorting_column == "pid":
            # Lives on the joined participant, not on InterviewTable.
            _sorting_col = ParticipantTable.pid
        elif sorting_column == "test_name":
            # Not a column on the table: sort by the same expression the row
            # is built from rather than by the output label, which only
            # Postgres would resolve.
            _sorting_col = test_name
        elif sorting_column == "n_reports":
            # Likewise a subquery rather than a column.
            _sorting_col = n_reports
        elif sorting_column == "n_interventions":
            _sorting_col = n_interventions
        elif sorting_column == "version_no":
            # On the joined version. Numbered in the order written, so it
            # orders published versions the way their semver does.
            _sorting_col = ProjectContentVersionTable.version_no
        else:
            _sorting_col = getattr(InterviewTable, sorting_column)

        conditions = list(
            self._interview_filters(
                project_id,
                interview_types=interview_types,
                selected_types=selected_types,
                statuses=statuses,
                languages=languages,
                created_from=created_from,
                created_to=created_to,
                completed=completed,
                search=search,
                pid=pid,
                reported=reported,
                intervened=intervened,
                versions=versions,
            ).values()
        )

        statement = (
            self._summary_statement(test_name, pid_column, n_reports, n_interventions)
            .where(*conditions)
            .order_by(
                _sorting_col.desc() if sorting_order == "desc" else _sorting_col.asc()
            )
            .offset(offset)
            .limit(limit)
        )

        count_statement = self._join_filter_sources(
            select(func.count()).select_from(InterviewTable)
        ).where(*conditions)

        total = self.session.execute(count_statement).scalar_one()
        rows = self.session.execute(statement).all()

        return [
            InterviewSummaryPublic.model_validate(row._mapping) for row in rows
        ], total

    def get_interview_ids(self, project_id: UUID4, **filters) -> list[UUID4]:
        """Every interview id `get_interviews` would page through.

        Takes the same filter keywords, through the same `_interview_filters`,
        so a bulk action on "all matching" covers exactly the rows the list
        counted. Oldest first, which is the order an export reads naturally in.
        """
        conditions = self._interview_filters(project_id, **filters).values()
        statement = (
            self._join_filter_sources(select(InterviewTable.id))
            .where(*conditions)
            .order_by(InterviewTable.created_at)
        )
        return list(self.session.execute(statement).scalars())

    # ================= Interview resume links =================

    def get_resume_target(
        self, project_id: UUID4, interview_id: UUID4
    ) -> InterviewTable:
        """The interview row a resume link would unlock, scoped to its project.

        Returns the ORM row rather than InterviewPublic because the caller has
        to reach the linked participant to check whether they have opted out,
        which the public model does not carry. Raises NoResultFound when the
        interview does not exist in this project.
        """
        return self.session.execute(
            select(InterviewTable)
            .options(
                joinedload(InterviewTable.project_participant).joinedload(
                    ProjectParticipantTable.participant
                )
            )
            .where(
                InterviewTable.id == interview_id,
                InterviewTable.project_id == project_id,
            )
        ).scalar_one()

    def get_resume_token(self, interview_id: UUID4) -> InterviewResumeTokenTable | None:
        """The most recently issued link for an interview, whatever its state.

        Returns revoked and redeemed rows too: the dashboard has to be able to
        say "already used" rather than silently offering to mint another.
        """
        return self.session.execute(
            select(InterviewResumeTokenTable)
            .where(InterviewResumeTokenTable.interview_id == interview_id)
            .order_by(InterviewResumeTokenTable.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    def create_resume_token(
        self,
        interview_id: UUID4,
        token_hash: str,
        expires_at: datetime.datetime,
        created_by: UUID4 | None,
    ) -> InterviewResumeTokenTable:
        """Issue a link, revoking any outstanding one for the same interview.

        Re-issuing has to invalidate the previous link, or "regenerate" would
        quietly widen access instead of replacing it.
        """
        self.revoke_resume_tokens(interview_id)

        token = InterviewResumeTokenTable(
            interview_id=interview_id,
            token_hash=token_hash,
            expires_at=expires_at,
            created_by=created_by,
        )
        self.session.add(token)
        self.session.commit()
        self.session.refresh(token)
        return token

    def revoke_resume_tokens(self, interview_id: UUID4) -> int:
        """Revoke every still-redeemable link for an interview. Returns the count.

        Redeemed rows are left alone: they are spent already, and stamping them
        as revoked would lose the record of when they were used.
        """
        result = self.session.execute(
            update(InterviewResumeTokenTable)
            .where(
                InterviewResumeTokenTable.interview_id == interview_id,
                InterviewResumeTokenTable.revoked_at.is_(None),
                InterviewResumeTokenTable.redeemed_at.is_(None),
            )
            .values(revoked_at=now())
        )
        self.session.commit()
        return result.rowcount or 0  # ty: ignore[missing-attribute]

    def redeem_resume_token(self, token_hash: str) -> InterviewTable:
        """Spend a resume link and return the interview it unlocks.

        Every rejection raises ResumeTokenError, which the API renders as one
        opaque 404 -- see that class. The row is stamped inside the same
        transaction as the lookup, so two concurrent redemptions cannot both
        succeed.
        """
        token = self.session.execute(
            select(InterviewResumeTokenTable).where(
                InterviewResumeTokenTable.token_hash == token_hash
            )
        ).scalar_one_or_none()

        if token is None:
            raise ResumeTokenError("no such resume token")
        if token.revoked_at is not None:
            raise ResumeTokenError(f"resume token {token.id} was revoked")
        if token.redeemed_at is not None:
            raise ResumeTokenError(
                f"resume token {token.id} was already redeemed at {token.redeemed_at}"
            )
        # Naive coming back out of the database; see app.utils.as_aware.
        if as_aware(token.expires_at) <= now():
            raise ResumeTokenError(
                f"resume token {token.id} expired at {token.expires_at}"
            )

        interview = self.session.get(InterviewTable, token.interview_id)
        if interview is None:
            raise ResumeTokenError(f"interview {token.interview_id} no longer exists")
        if interview.status == InterviewStatus.COMPLETED:
            raise ResumeTokenError(f"interview {interview.id} is already completed")

        token.redeemed_at = now()
        self.session.commit()
        self.session.refresh(interview)
        return interview

    def get_interview_facets(
        self,
        project_id: UUID4,
        interview_types: list[InterviewType] | None = None,
        selected_types: list[InterviewType] | None = None,
        statuses: list[InterviewStatus] | None = None,
        languages: list[str] | None = None,
        created_from: datetime.datetime | None = None,
        created_to: datetime.datetime | None = None,
        completed: bool | None = None,
        search: str | None = None,
        pid: str | None = None,
        reported: bool | None = None,
        intervened: bool | None = None,
        versions: list[int] | None = None,
    ) -> dict[str, dict[str, int]]:
        """Distinct values and their counts for each filterable column.

        The client cannot derive these: it only ever holds one page. Each
        facet is counted with every *other* filter applied, so the numbers
        answer "how many would I get if I also picked this one".
        """
        filters = self._interview_filters(
            project_id,
            interview_types=interview_types,
            selected_types=selected_types,
            statuses=statuses,
            languages=languages,
            created_from=created_from,
            created_to=created_to,
            completed=completed,
            search=search,
            pid=pid,
            reported=reported,
            intervened=intervened,
            versions=versions,
        )

        columns = {
            "status": InterviewTable.status,
            "language": InterviewTable.language,
            "type": InterviewTable.type,
            # Not a column but a yes/no reading of one: the filter is a
            # boolean, so the facet has to offer the two values it accepts
            # rather than every distinct count.
            "reported": case(
                (
                    select(MessageReportTable.id)
                    .where(MessageReportTable.interview_id == InterviewTable.id)
                    .exists(),
                    "true",
                ),
                else_="false",
            ),
            "intervened": case((self._has_intervention(), "true"), else_="false"),
            # NULL for interviews without a version, which the loop drops: a
            # filter on the version cannot select them.
            "version": ProjectContentVersionTable.version_no,
        }

        facets: dict[str, dict[str, int]] = {}
        for facet, column in columns.items():
            conditions = [
                condition for key, condition in filters.items() if key != facet
            ]
            statement = (
                # `select_from` rather than letting the joins infer their left
                # side: the `reported` facet's column is an expression, not an
                # InterviewTable column, and with that leftmost SQLAlchemy
                # cannot tell what the outer joins hang off.
                self._join_filter_sources(
                    select(column, func.count()).select_from(InterviewTable)
                )
                .where(*conditions)
                .group_by(column)
            )
            facets[facet] = {
                str(value): count
                for value, count in self.session.execute(statement).all()
                if value is not None
            }

        return facets

    def get_version_names(
        self, project_id: UUID4, version_nos: Sequence[int]
    ) -> dict[int, str]:
        """What the version facet calls each version: its semver for a
        published one, its number otherwise, then the label it was saved
        with. The client cannot name them, holding one page of interviews."""
        if not version_nos:
            return {}
        version = ProjectContentVersionTable
        rows = self.session.execute(
            select(
                version.version_no,
                version.major,
                version.minor,
                version.patch,
                version.label,
            ).where(
                version.project_id == project_id,
                version.version_no.in_(version_nos),
            )
        )
        names = {}
        for no, major, minor, patch, label in rows:
            name = f"v{major}.{minor}.{patch}" if major is not None else f"#{no}"
            names[no] = f"{name} · {label}" if label else name
        return names

    def get_interview(
        self,
        project_id: UUID4,
        interview_id: UUID4,
        full: bool = False,
    ) -> InterviewPublic:
        """Fetch an interview scoped to its project. Raises NoResultFound.

        `full=True` includes the transcript. Without it the row is read
        through `InterviewBase`, which declares no messages: Pydantic reads
        every declared attribute, so validating `InterviewPublic` straight from
        the row would load the whole transcript through the lazy relationship
        no matter what the caller asked for. `n_messages` therefore comes from
        SQL rather than `len(messages)`.
        """
        options = [
            # test_name walks test_run -> test_setup; join it rather than
            # emitting two lazy loads per interview.
            joinedload(InterviewTable.test_run).joinedload(TestRunTable.test_setup),
        ]
        if full:
            options += [
                selectinload(InterviewTable.messages)
                .selectinload(MessageTable.codings)
                .joinedload(CodingTable.user),
                selectinload(InterviewTable.messages)
                .selectinload(MessageTable.comments)
                .selectinload(MessageCommentTable.replies)
                .joinedload(MessageCommentTable.user),
                selectinload(InterviewTable.messages)
                .selectinload(MessageTable.comments)
                .joinedload(MessageCommentTable.user),
                # `MessagePublic` declares `reports`, so the transcript reads
                # the relationship whether or not this is here; without it
                # that is a query per message. Same reasoning as
                # `_message_options`.
                selectinload(InterviewTable.messages).selectinload(
                    MessageTable.reports
                ),
            ]

        statement = (
            select(InterviewTable, InterviewTable.n_messages.label("n_messages"))
            .options(*options)
            .where(InterviewTable.project_id == project_id)
            .where(InterviewTable.id == interview_id)
        )
        interview, n_messages = self.session.execute(statement).one()

        if full:
            return InterviewPublic.model_validate(interview).model_copy(
                update={"n_messages": n_messages}
            )
        # Validated models are taken as they are, so the guide is not checked
        # twice.
        base = InterviewBase.model_validate(interview)
        return InterviewPublic.model_validate({**dict(base), "n_messages": n_messages})

    def update_interview_status(
        self,
        project_id: UUID4,
        interview_id: UUID4,
        status: InterviewStatus | None = None,
        time_spent: int = 0,
        end_reason: InterviewEndReason | None = None,
    ):
        """Record a session's status and time, and enqueue the webhook
        deliveries a change reports, in one transaction: no event for a write
        that rolled back, none lost for one that committed.

        The library writes `ACTIVE` on every connect and `INACTIVE` on every
        exit of an unfinished interview, so a reload or resume is `INACTIVE`
        then `ACTIVE` again. Only the first `ACTIVE` is a start
        (`started_at`), and `INACTIVE` reports nothing: `interview.abandoned`
        comes from an idle sweep instead.
        """
        previous = None
        if status is not None:
            previous = self.session.execute(
                select(InterviewTable.status, InterviewTable.started_at).where(
                    InterviewTable.project_id == project_id,
                    InterviewTable.id == interview_id,
                )
            ).one_or_none()

        values: dict = {
            "last_updated": now(),
            "total_time_spent": InterviewTable.total_time_spent + time_spent,
        }
        if status is not None:
            values["status"] = status
            # Any other status means the interview has not ended.
            values["end_reason"] = (
                end_reason if status == InterviewStatus.COMPLETED else None
            )
            if (
                status == InterviewStatus.ACTIVE
                and previous is not None
                and previous.started_at is None
            ):
                values["started_at"] = values["last_updated"]

        statement = (
            update(InterviewTable)
            .where(InterviewTable.project_id == project_id)
            .where(InterviewTable.id == interview_id)
            .values(**values)
        )
        self.session.execute(statement)

        event = (
            None
            if previous is None
            else _status_event(previous.status, previous.started_at, status)
        )
        if event is not None:
            WebhookRepository(self.session).enqueue(event, interview_id)

        self.session.commit()

    def completion_redirect(
        self, project_id: UUID4, interview_id: UUID4
    ) -> RedirectFrame | None:
        """Where the respondent of a completed interview is sent, filled in
        from the interview's external param values, or None when nowhere:
        a test interview (unless started from a shared test link that
        redirects), an ending the project does not redirect (the security
        check's always), or an interview not completed.
        """
        row = self.session.execute(
            select(
                InterviewTable.type,
                InterviewTable.redirects_on_completion,
                InterviewTable.status,
                InterviewTable.end_reason,
                InterviewTable.external_params,
                ProjectTable.redirects,
            )
            .join(ProjectTable, ProjectTable.id == InterviewTable.project_id)
            .where(
                InterviewTable.project_id == project_id,
                InterviewTable.id == interview_id,
            )
        ).one_or_none()
        if row is None:
            return None
        type_, redirects_on_completion, status, end_reason, values, redirects = row
        if (
            (type_ != InterviewType.DISTRIBUTED and not redirects_on_completion)
            or status != InterviewStatus.COMPLETED
            or redirects is None
            or (template := redirects.url_for(end_reason)) is None
        ):
            return None

        url, missing = render_redirect_url(template, values or {})
        if missing:
            logger.warning(
                "Interview %s redirects with no value for %s",
                interview_id,
                ", ".join(sorted(missing)),
            )
        return RedirectFrame(url=url, delay_seconds=redirects.delay_seconds)

    # ==================== Message Methods ====================

    @staticmethod
    def _message_options():
        """Eager-load what MessagePublic serializes.

        `MessagePublic` declares `codings`, `comments` and `reports`, and the
        first two declare children of their own (the coding's author, the
        comment's replies), so validating a message emits a query per
        relationship -- one per message, whether or not any exist.
        selectinload collapses that into a fixed number of queries for the
        whole result set.

        Anything added to `MessagePublic` belongs here too, or it costs a
        query per message on every transcript read.
        """
        return (
            selectinload(MessageTable.codings).joinedload(CodingTable.user),
            selectinload(MessageTable.comments).joinedload(MessageCommentTable.user),
            selectinload(MessageTable.comments)
            .selectinload(MessageCommentTable.replies)
            .joinedload(MessageCommentTable.user),
            selectinload(MessageTable.reports),
            selectinload(MessageTable.input_events),
        )

    def insert_message(
        self,
        message_id: int,
        content: str,
        role: MessageRole,
        interview_id: UUID4,
        project_id: UUID4,
        message_type: MessageType = MessageType.TEXT,
        can_answer: bool = True,
        include_in_history: bool = True,
        attachment: Path | None = None,
        audio_file: str | None = None,
        survey_item: SurveyItem | None = None,
        image: Image | list[Image] | None = None,
        section: int | None = None,
        main_question: int | None = None,
        sub_question: int | None = None,
        is_introduction: bool = False,
        outro: bool = False,
        timed_message_id: UUID | None = None,
        skipped_by_condition: bool = False,
        security_intervention: SecurityIntervention | None = None,
        suggested_probe: str | None = None,
        section_id: UUID | None = None,
        question_id: UUID | None = None,
    ) -> int:
        message = MessageTable(
            section_id=section_id,
            question_id=question_id,
            content=content,
            project_id=project_id,
            message_type=message_type,
            can_answer=can_answer,
            include_in_history=include_in_history,
            attachment=attachment,
            audio_file=audio_file,
            role=role,
            interview_id=interview_id,
            message_id=message_id,
            section=section,
            main_question=main_question,
            sub_question=sub_question,
            image=image,
            survey_item=survey_item,
            is_introduction=is_introduction,
            outro=outro,
            timed_message_id=timed_message_id,
            skipped_by_condition=skipped_by_condition,
            security_intervention=security_intervention,
            suggested_probe=suggested_probe,
        )
        self.session.add(message)
        try:
            self.session.execute(
                update(InterviewTable)
                .where(InterviewTable.id == interview_id)
                .where(InterviewTable.project_id == project_id)
                .values(last_updated=now())
            )
            self.session.commit()
        except IntegrityError as error:
            self.session.rollback()
            if is_foreign_key_violation(error):
                raise InterviewGoneError(interview_id) from error
            logger.warning(
                "Skipping duplicate message insert "
                "(project_id=%s interview_id=%s message_id=%s role=%s); "
                "an existing row with this (message_id, interview_id, project_id) "
                "is already persisted.",
                project_id,
                interview_id,
                message_id,
                role,
            )
            return message_id

        if security_intervention is not None:
            self._flag_safety_intervention(message, security_intervention)
        elif message_type == MessageType.SECURITY_OVERRIDE:
            self._record_safety_override(interview_id, content)

        return message.message_id

    def _flag_safety_intervention(
        self, message: MessageTable, intervention: SecurityIntervention
    ) -> None:
        """Put a safety-check intervention in the review queues.

        Done here rather than in the library, which only knows the persistence
        protocol: the queues are this app's, and the intervention message is
        the one write that says the check acted -- a triggered assessment can
        still be cancelled before the respondent is shown anything.

        Synthetic tests are never flagged, and manual tests reach the
        project's queue but not the platform's; see `MessageReportTable`. The
        decision and its reasoning come off the `assess_security` task the
        check wrote just before (`SafetyFlag`), and the flag names the answer
        that task assessed, falling back to the intervention itself when it
        cannot be found. Never raises: a review queue missing a row must not
        cost a respondent their session.
        """
        try:
            interview_type = self.session.scalar(
                select(InterviewTable.type).where(
                    InterviewTable.id == message.interview_id
                )
            )
            if interview_type == InterviewType.SYNTHETIC_TEST:
                return

            task = self.session.scalars(
                select(TaskTable)
                .where(
                    TaskTable.interview_id == message.interview_id,
                    TaskTable.task == SECURITY_TASK,
                    TaskTable.reason.is_not(None),
                )
                .order_by(TaskTable.created_at.desc(), TaskTable.message_id.desc())
                .limit(1)
            ).first()

            decision = task.reason if task and task.reason else "unknown"
            evaluation = _evaluation(task.response if task else None, decision)

            flagged_id = message.id
            if task is not None:
                flagged_id = (
                    self.session.scalar(
                        select(MessageTable.id).where(
                            MessageTable.interview_id == message.interview_id,
                            MessageTable.message_id == task.message_id,
                            MessageTable.role == MessageRole.USER,
                        )
                    )
                    or message.id
                )

            self.session.add(
                MessageReportTable(
                    message_id=flagged_id,
                    interview_id=message.interview_id,
                    project_id=message.project_id,
                    source=ReportSource.SAFETY_CHECK,
                    safety=SafetyFlag(
                        decision=decision,
                        probability=evaluation.get("probability"),
                        reasoning=evaluation.get("reasoning"),
                        action=intervention.action,
                        respondent_override=intervention.respondent_override,
                    ),
                )
            )
            self.session.commit()
        except Exception:
            self.session.rollback()
            logger.exception(
                "Could not flag the safety intervention on interview %s",
                message.interview_id,
            )

    def _record_safety_override(self, interview_id: UUID4, answer: str) -> None:
        """Note the respondent's answer to the latest intervention on its flag.

        The answer arrives as a message of its own after the flag is written.
        Reviewers need it on the flag: an intervention the respondent
        overrode, carrying on past it, is the one most worth a look.
        """
        try:
            report = self.session.scalars(
                select(MessageReportTable)
                .where(
                    MessageReportTable.interview_id == interview_id,
                    MessageReportTable.source == ReportSource.SAFETY_CHECK,
                )
                .order_by(MessageReportTable.created_at.desc())
                .limit(1)
            ).first()
            if report is None or report.safety is None:
                return

            report.safety = report.safety.model_copy(
                update={"override": SecurityOverride(answer)}
            )
            self.session.commit()
        except Exception:
            self.session.rollback()
            logger.exception(
                "Could not record the safety override on interview %s", interview_id
            )

    async def save_media(self, image: Image | Audio | Video): ...

    def update_feedback(
        self,
        message_id: int,
        interview_id: UUID4,
        feedback: Feedback | None,
    ):
        """Updates a message with feedback"""

        statement = (
            update(MessageTable)
            .where(MessageTable.message_id == message_id)
            .where(MessageTable.interview_id == interview_id)
            .values(feedback=feedback)
        )
        self.session.execute(statement)
        self.session.commit()

    def create_message_report(
        self,
        interview_id: UUID4,
        project_id: UUID4,
        report: MessageReportCreate,
    ) -> MessageReportPublic:
        """Record a respondent's report of one interviewer question.

        `report.message_id` is the interview-scoped integer the respondent's
        client knows; the report stores the message's row uuid, so the lookup
        happens here. Raises NoResultFound when that message is not in this
        interview, which is what scopes the write -- the caller passes the
        interview and project from the token, never from the request body.

        Reports are appended, never updated: reporting the same question twice
        is two reports. A respondent who reports, reconsiders and reports
        again has said something a reviewer should see, and collapsing it onto
        one row would hide the second reason behind the first.
        """
        message_uuid = self.session.execute(
            select(MessageTable.id).where(
                MessageTable.message_id == report.message_id,
                MessageTable.interview_id == interview_id,
                MessageTable.project_id == project_id,
            )
        ).scalar_one()

        row = MessageReportTable(
            message_id=message_uuid,
            interview_id=interview_id,
            project_id=project_id,
            reason=report.reason,
            comment=report.comment,
        )
        self.session.add(row)
        self.session.commit()
        self.session.refresh(row)

        return MessageReportPublic.model_validate(row)

    def create_input_event(
        self,
        interview_id: UUID4,
        project_id: UUID4,
        event: AnswerInputEventCreate,
    ) -> AnswerInputEventPublic:
        """Record something the respondent did while answering a question.

        Scoped like `create_message_report`: `event.message_id` is looked up
        in the interview the caller passes from the token, and NoResultFound
        is raised when it is not there.
        """
        message_uuid = self.session.execute(
            select(MessageTable.id).where(
                MessageTable.message_id == event.message_id,
                MessageTable.interview_id == interview_id,
                MessageTable.project_id == project_id,
            )
        ).scalar_one()

        row = AnswerInputEventTable(
            message_id=message_uuid,
            interview_id=interview_id,
            project_id=project_id,
            kind=event.kind,
            length=event.length,
            duration_ms=event.duration_ms,
        )
        self.session.add(row)
        self.session.commit()
        self.session.refresh(row)

        return AnswerInputEventPublic.model_validate(row)

    def get_last_message(
        self,
        interview_id: UUID4,
        project_id: UUID4,
        role: MessageRole | None = None,
    ) -> MessagePublic | None:
        """Fetch the most recent message of an interview, optionally
        restricted to a role. Returns None if there are no matches."""
        statement = (
            select(MessageTable)
            .options(*self._message_options())
            .where(MessageTable.interview_id == interview_id)
            .where(MessageTable.project_id == project_id)
            .order_by(MessageTable.message_id.desc())
            .limit(1)
        )
        if role is not None:
            statement = statement.where(MessageTable.role == role)
        message = self.session.execute(statement).scalars().first()
        return MessagePublic.model_validate(message) if message else None

    def get_message(
        self,
        message_id: int,
        interview_id: UUID4,
        project_id: UUID4,
    ) -> MessagePublic:
        """Fetch a single message scoped to an interview. Raises NoResultFound."""
        statement = (
            select(MessageTable)
            .options(*self._message_options())
            .where(MessageTable.message_id == message_id)
            .where(MessageTable.interview_id == interview_id)
            .where(MessageTable.project_id == project_id)
        )
        message = self.session.execute(statement).scalar_one()
        return MessagePublic.model_validate(message)

    def get_messages(
        self,
        interview_id: UUID4,
        project_id: UUID4,
    ) -> list[MessagePublic]:
        statement = (
            select(MessageTable)
            .options(*self._message_options())
            .where(MessageTable.interview_id == interview_id)
            .where(MessageTable.project_id == project_id)
        )
        messages = self.session.execute(statement).scalars().all()
        return [MessagePublic.model_validate(message) for message in messages]

    # ==================== Task Methods ====================

    def insert_task(
        self,
        message_id: int,
        interview_id: UUID4,
        project_id: UUID4,
        task: str,
        reason: str | None = None,
        context: str | None = None,
        content: str | None = None,
        response: str | None = None,
        model: str | None = None,
        time_spend: int | None = None,
    ):
        new_task = TaskTable(
            message_id=message_id,
            interview_id=interview_id,
            project_id=project_id,
            task=task,
            reason=reason,
            context=context,
            content=content,
            response=response,
            model=model,
            time_spend=time_spend,
        )
        self.session.add(new_task)
        try:
            self.session.commit()
        except IntegrityError as error:
            # Rolled back either way so the session stays usable for the
            # status update AInterviewer makes on its way out.
            self.session.rollback()
            if is_foreign_key_violation(error):
                raise InterviewGoneError(interview_id) from error
            raise

    # ==================== Interviewee Methods ====================

    def any_of_type(
        self,
        project_id: UUID4,
        interview_ids: Sequence[UUID4],
        interview_type: InterviewType,
    ) -> bool:
        """Whether any of these interviews of the project is of this type."""
        if not interview_ids:
            return False
        return bool(
            self.session.scalar(
                select(
                    exists().where(
                        InterviewTable.project_id == project_id,
                        InterviewTable.id.in_(interview_ids),
                        InterviewTable.type == interview_type,
                    )
                )
            )
        )

    def interview_in_project(self, interview_id: UUID4, project_id: UUID4) -> bool:
        return bool(
            self.session.scalar(
                select(
                    exists().where(
                        InterviewTable.id == interview_id,
                        InterviewTable.project_id == project_id,
                    )
                )
            )
        )

    def add_interviewee(self, project_id: UUID4, interviewee: IntervieweeCreate):
        self.session.add(
            IntervieweeTable(project_id=project_id, **interviewee.model_dump())
        )
        self.session.commit()

    def get_interviewee(
        self, project_id: UUID4, interview_id: UUID4
    ) -> IntervieweePublic:
        statement = select(IntervieweeTable).where(
            IntervieweeTable.project_id == project_id,
            IntervieweeTable.interview_id == interview_id,
        )
        interviewee = self.session.execute(statement).scalar_one()

        return IntervieweePublic.model_validate(interviewee)
