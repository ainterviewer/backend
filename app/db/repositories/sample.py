from uuid import UUID

from pydantic import UUID4
from sqlalchemy import delete, insert, select, update

from ainterviewer.utils import now

from ...schemas.samples import SampleCreate, SampleRules, SampleUpdate
from ..tables import (
    AnalysisSampleMemberTable,
    AnalysisSampleOverrideTable,
    AnalysisSampleTable,
    InterviewTable,
)
from .base import BaseRepository
from .errors import (
    DefaultSampleError,
    SampleFrozenError,
    SampleNameTakenError,
    SampleNotFoundError,
)

#: What a project's first sample is called: distributed interviews, any status.
DEFAULT_SAMPLE_NAME = "All respondents"


def sample_rules(sample: AnalysisSampleTable) -> SampleRules:
    """The stored rules, validated: the column is plain JSON."""
    return SampleRules.model_validate(sample.rules)


class SampleRepository(BaseRepository):
    """Analysis samples: their rules, pins and frozen snapshots.

    Every method takes the project and filters on it, so a sample id from
    another project is not found rather than read (see `AnalysisRepository`).
    What a sample *holds* is worked out in `app/services/analysis/samples.py`;
    this stores what defines it.

    Every change to what a sample holds bumps its `revision` in SQL, from the
    stored value rather than the loaded one, so two writers never write the
    same number.
    """

    # ==================== Reading ====================

    def for_project(self, project_id: UUID4) -> list[AnalysisSampleTable]:
        """The project's samples, default first, then by name."""
        return list(
            self.session.execute(
                select(AnalysisSampleTable)
                .where(AnalysisSampleTable.project_id == project_id)
                .order_by(
                    AnalysisSampleTable.is_default.desc(), AnalysisSampleTable.name
                )
            )
            .scalars()
            .all()
        )

    def get(self, project_id: UUID4, sample_id: UUID4) -> AnalysisSampleTable:
        sample = self.session.execute(
            select(AnalysisSampleTable).where(
                AnalysisSampleTable.id == sample_id,
                AnalysisSampleTable.project_id == project_id,
            )
        ).scalar_one_or_none()
        if sample is None:
            raise SampleNotFoundError("Sample not found")
        return sample

    def get_default(self, project_id: UUID4) -> AnalysisSampleTable:
        """The project's default sample, made now if it has none."""
        sample = self.session.execute(
            select(AnalysisSampleTable).where(
                AnalysisSampleTable.project_id == project_id,
                AnalysisSampleTable.is_default,
            )
        ).scalar_one_or_none()
        if sample is None:
            sample = self.ensure_default(project_id)
            self.session.commit()
        return sample

    def overrides(self, sample_id: UUID) -> list[AnalysisSampleOverrideTable]:
        return list(
            self.session.execute(
                select(AnalysisSampleOverrideTable)
                .where(AnalysisSampleOverrideTable.sample_id == sample_id)
                .order_by(AnalysisSampleOverrideTable.created_at)
            )
            .scalars()
            .all()
        )

    # ==================== Writing ====================

    def ensure_default(self, project_id: UUID4) -> AnalysisSampleTable:
        """Give the project a default sample if it has none. Does not commit,
        so project creation can make one in its own transaction.

        Every project gets one when it is made; this is also the repair for
        one that somehow has none. A project with samples but no default makes
        its oldest the default rather than adding an "All respondents" beside
        an existing one of that name.
        """
        samples = list(
            self.session.execute(
                select(AnalysisSampleTable)
                .where(AnalysisSampleTable.project_id == project_id)
                .order_by(AnalysisSampleTable.created_at)
            )
            .scalars()
            .all()
        )
        for sample in samples:
            if sample.is_default:
                return sample
        if samples:
            samples[0].is_default = True
            self.session.flush()
            return samples[0]

        sample = AnalysisSampleTable(
            project_id=project_id,
            name=DEFAULT_SAMPLE_NAME,
            rules=SampleRules().model_dump(mode="json"),
            is_default=True,
        )
        self.session.add(sample)
        self.session.flush()
        return sample

    def copy_all(self, source_project_id: UUID4, target_project_id: UUID4) -> None:
        """Copy every sample's definition to another project. Does not commit.

        The rules, names and which is the default, but not the pins or a
        frozen snapshot: those name interviews, and a copied project has none.
        Nor the version and date rules: version numbers are each project's
        own count, so the source's would name whatever the copy's versions
        of those numbers turn out to be, and dates bound the source's
        fieldwork. A survey rule's question and option ids still hold, since
        the copy's guide keeps them.
        """
        for sample in self.for_project(source_project_id):
            rules = sample_rules(sample).model_copy(
                update={"versions": None, "created_from": None, "created_before": None}
            )
            self.session.add(
                AnalysisSampleTable(
                    project_id=target_project_id,
                    name=sample.name,
                    description=sample.description,
                    rules=rules.model_dump(mode="json"),
                    is_default=sample.is_default,
                )
            )
        self.session.flush()

    def create(
        self, project_id: UUID4, user_id: UUID4 | None, data: SampleCreate
    ) -> AnalysisSampleTable:
        self._require_free_name(project_id, data.name)
        sample = AnalysisSampleTable(
            project_id=project_id,
            name=data.name,
            description=data.description,
            rules=data.rules.model_dump(mode="json"),
            created_by_id=user_id,
        )
        self.session.add(sample)
        self.session.commit()
        self.session.refresh(sample)
        return sample

    def update(
        self, project_id: UUID4, sample_id: UUID4, data: SampleUpdate
    ) -> AnalysisSampleTable:
        sample = self.get(project_id, sample_id)
        changes = data.model_dump()
        if "rules" in changes and sample.frozen_at is not None:
            raise SampleFrozenError(
                f"'{sample.name}' is frozen, so its rules cannot change. "
                "Unfreeze it first."
            )
        if "name" in changes and changes["name"] != sample.name:
            self._require_free_name(project_id, changes["name"], exclude=sample.id)

        values = dict(changes)
        if "rules" in changes:
            values["rules"] = SampleRules.model_validate(changes["rules"]).model_dump(
                mode="json"
            )
            values["revision"] = AnalysisSampleTable.revision + 1
        if values:
            self._update(sample.id, **values)
        return self.get(project_id, sample_id)

    def delete(self, project_id: UUID4, sample_id: UUID4) -> None:
        sample = self.get(project_id, sample_id)
        if sample.is_default:
            raise DefaultSampleError(
                f"'{sample.name}' is the project's default sample. Make another "
                "sample the default before deleting it."
            )
        self.session.execute(
            delete(AnalysisSampleTable).where(AnalysisSampleTable.id == sample.id)
        )
        self.session.commit()

    def set_default(self, project_id: UUID4, sample_id: UUID4) -> AnalysisSampleTable:
        sample = self.get(project_id, sample_id)
        if not sample.is_default:
            # Cleared first and flushed: the partial unique index would refuse
            # two defaults for the moment between the two statements.
            self.session.execute(
                update(AnalysisSampleTable)
                .where(
                    AnalysisSampleTable.project_id == project_id,
                    AnalysisSampleTable.is_default,
                )
                .values(is_default=False)
            )
            self.session.flush()
            self._update(sample.id, is_default=True)
        return self.get(project_id, sample_id)

    def set_override(
        self, project_id: UUID4, sample_id: UUID4, interview_id: UUID4, included: bool
    ) -> AnalysisSampleTable:
        sample = self.get(project_id, sample_id)
        self._require_interview(project_id, interview_id)
        existing = self.session.execute(
            select(AnalysisSampleOverrideTable).where(
                AnalysisSampleOverrideTable.sample_id == sample.id,
                AnalysisSampleOverrideTable.interview_id == interview_id,
            )
        ).scalar_one_or_none()
        if existing is None:
            self.session.add(
                AnalysisSampleOverrideTable(
                    sample_id=sample.id, interview_id=interview_id, included=included
                )
            )
        elif existing.included == included:
            return sample
        else:
            existing.included = included
        self._update(sample.id, revision=AnalysisSampleTable.revision + 1)
        return self.get(project_id, sample_id)

    def clear_override(
        self, project_id: UUID4, sample_id: UUID4, interview_id: UUID4
    ) -> AnalysisSampleTable:
        sample = self.get(project_id, sample_id)
        result = self.session.execute(
            delete(AnalysisSampleOverrideTable).where(
                AnalysisSampleOverrideTable.sample_id == sample.id,
                AnalysisSampleOverrideTable.interview_id == interview_id,
            )
        )
        if result.rowcount:  # ty: ignore[missing-attribute]
            self._update(sample.id, revision=AnalysisSampleTable.revision + 1)
        return self.get(project_id, sample_id)

    def freeze(
        self, project_id: UUID4, sample_id: UUID4, interview_ids: list[UUID]
    ) -> AnalysisSampleTable:
        """Store `interview_ids` as the sample's snapshot. Freezing a frozen
        sample is a no-op: the snapshot it already holds is the one it was
        frozen with, and re-freezing would quietly take in new interviews.

        Marked frozen first, and only if it is not yet: of two freezes at
        once, the second waits for the first's write lock and then finds
        nothing to mark, instead of storing the snapshot a second time."""
        sample = self.get(project_id, sample_id)
        marked = self.session.execute(
            update(AnalysisSampleTable)
            .where(
                AnalysisSampleTable.id == sample.id,
                AnalysisSampleTable.frozen_at.is_(None),
            )
            .values(
                frozen_at=now(),
                updated_at=now(),
                revision=AnalysisSampleTable.revision + 1,
            )
        )
        if marked.rowcount and interview_ids:  # ty: ignore[missing-attribute]
            self.session.execute(
                insert(AnalysisSampleMemberTable),
                [
                    {"sample_id": sample.id, "interview_id": interview_id}
                    for interview_id in interview_ids
                ],
            )
        self.session.commit()
        self.session.expire_all()
        return self.get(project_id, sample_id)

    def unfreeze(self, project_id: UUID4, sample_id: UUID4) -> AnalysisSampleTable:
        sample = self.get(project_id, sample_id)
        if sample.frozen_at is None:
            return sample
        self.session.execute(
            delete(AnalysisSampleMemberTable).where(
                AnalysisSampleMemberTable.sample_id == sample.id
            )
        )
        self._update(
            sample.id, frozen_at=None, revision=AnalysisSampleTable.revision + 1
        )
        return self.get(project_id, sample_id)

    # ==================== Helpers ====================

    def _update(self, sample_id: UUID, **values) -> None:
        self.session.execute(
            update(AnalysisSampleTable)
            .where(AnalysisSampleTable.id == sample_id)
            .values(updated_at=now(), **values)
        )
        self.session.commit()
        # The UPDATE went around the identity map, so the next read must not
        # be served the copy loaded before it.
        self.session.expire_all()

    def _require_free_name(
        self, project_id: UUID4, name: str, exclude: UUID | None = None
    ) -> None:
        statement = select(AnalysisSampleTable.id).where(
            AnalysisSampleTable.project_id == project_id,
            AnalysisSampleTable.name == name,
        )
        if exclude is not None:
            statement = statement.where(AnalysisSampleTable.id != exclude)
        if self.session.execute(statement).first() is not None:
            raise SampleNameTakenError(f"This project already has a sample '{name}'")

    def _require_interview(self, project_id: UUID4, interview_id: UUID4) -> None:
        found = self.session.execute(
            select(InterviewTable.id).where(
                InterviewTable.id == interview_id,
                InterviewTable.project_id == project_id,
            )
        ).first()
        if found is None:
            raise SampleNotFoundError("Interview not found")
