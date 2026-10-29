from pydantic import UUID4
from sqlalchemy import select

from ..tables import InterviewTable, RuntimeVersionTable
from .base import BaseRepository


class NoRuntimeVersion(LookupError):
    """No runtime version to run on: none was set, and there is no default."""


class RuntimeRepository(BaseRepository):
    """Repository for runtime versions, and which one each interview runs on."""

    def default_version(self) -> str | None:
        return self.session.execute(
            select(RuntimeVersionTable.version).where(RuntimeVersionTable.is_default)
        ).scalar_one_or_none()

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
