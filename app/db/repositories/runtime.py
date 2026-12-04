from pydantic import UUID4
from sqlalchemy import exists, select

from ...types import InterviewType, RuntimeVersionStatus
from ..tables import (
    InterviewTable,
    ProjectContentTable,
    ProjectContentVersionTable,
    RuntimeVersionTable,
)
from .base import BaseRepository


class NoRuntimeVersion(LookupError):
    """No runtime version to run on: none was set, and there is no default."""


class RuntimeRepository(BaseRepository):
    """Repository for runtime versions, and which one each interview runs on."""

    def default_version(self) -> str | None:
        return self.session.execute(
            select(RuntimeVersionTable.version).where(RuntimeVersionTable.is_default)
        ).scalar_one_or_none()

    def status(self, version: str) -> RuntimeVersionStatus | None:
        return self.session.execute(
            select(RuntimeVersionTable.status).where(
                RuntimeVersionTable.version == version
            )
        ).scalar_one_or_none()

    def has_real_interview(self, project_id: UUID4) -> bool:
        """Whether a respondent has started an interview of the project: a
        test does not count."""
        return self.session.execute(
            select(
                exists().where(
                    InterviewTable.project_id == project_id,
                    InterviewTable.type == InterviewType.DISTRIBUTED,
                )
            )
        ).scalar_one()

    def target_version(self, project_id: UUID4) -> str:
        """The runtime version the project's draft publishes to, and its tests
        run on.

        The default until a respondent has started an interview. From then on
        the project keeps the runtime version of its published version, so
        its interviewer does not change mid-fieldwork, until that version is
        retired. Moving to a newer one is an explicit upgrade.
        """
        if self.has_real_interview(project_id):
            published = self.session.execute(
                select(ProjectContentVersionTable.runtime_version)
                .join(
                    ProjectContentTable,
                    ProjectContentTable.published_version_id
                    == ProjectContentVersionTable.id,
                )
                .where(ProjectContentTable.project_id == project_id)
            ).scalar_one_or_none()
            if published is not None and self.status(published) not in (
                None,
                RuntimeVersionStatus.RETIRED,
            ):
                return published

        default = self.default_version()
        if default is None:
            raise NoRuntimeVersion("There is no default runtime version")
        return default

    def interview_version(self, project_id: UUID4, interview_id: UUID4) -> str:
        """The runtime version an interview runs on: its own, or the default
        for one created before it had one."""
        version = self.session.execute(
            select(InterviewTable.runtime_version).where(
                InterviewTable.project_id == project_id,
                InterviewTable.id == interview_id,
            )
        ).scalar_one()

        if version is None:
            version = self.default_version()
        if version is None:
            raise NoRuntimeVersion(f"Interview {interview_id} has no runtime version")

        return version

    def record_session(
        self, project_id: UUID4, interview_id: UUID4, lib_version: str
    ) -> None:
        """Note the library version a session of the interview runs on."""
        interview = self.session.execute(
            select(InterviewTable).where(
                InterviewTable.project_id == project_id,
                InterviewTable.id == interview_id,
            )
        ).scalar_one()

        # Reassigned, not appended: a JSON column does not see in-place changes.
        interview.runtime_lib_versions = [
            *(interview.runtime_lib_versions or []),
            lib_version,
        ]
        self.session.commit()
