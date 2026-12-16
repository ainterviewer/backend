"""Analysis samples: the respondents an analysis view counts over.

Viewers read them; editors define them. See `app/services/analysis/samples.py`
for what a sample holds, and `SampleRepository` for how it is stored.

Plain `def` routes on purpose: resolving a sample is synchronous database
work (see the note in `monitoring.py`).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import UUID4

from ....dependencies import (
    DBSession,
    ProjectEditor,
    ProjectViewer,
    ScopeChecker,
    require_preview,
)
from ....schemas.common import OffsetParams, PaginatedResponse
from ....schemas.samples import (
    SampleCreate,
    SampleInterview,
    SampleOverrideRequest,
    SamplePreview,
    SamplePreviewRequest,
    SamplePublic,
    SampleStats,
    SampleUpdate,
)
from ....services.analysis import samples as sample_service
from ....types import PreviewFeature
from ....types import Scope as TokenScope

# A sample is what Explore, coding and the report count over, so either of
# their preview features opens it. Closed to demo accounts with the rest of
# analysis.
router = APIRouter(
    prefix="/projects/{project_id}/analysis/samples",
    tags=["samples"],
    dependencies=[
        Depends(require_preview(PreviewFeature.CODEBOOK, PreviewFeature.REPORT)),
        Depends(ScopeChecker(TokenScope.USER)),
    ],
)


@router.get("")
def list_samples(
    project_id: UUID4, db: DBSession, _: ProjectViewer
) -> list[SamplePublic]:
    """The project's samples, default first. A project always has one."""
    db.samples.get_default(project_id)
    return [
        sample_service.sample_public(db, sample)
        for sample in db.samples.for_project(project_id)
    ]


@router.post("", status_code=201)
def create_sample(
    project_id: UUID4, data: SampleCreate, db: DBSession, jwt: ProjectEditor
) -> SamplePublic:
    sample = db.samples.create(project_id, jwt.user_id, data)
    return sample_service.sample_public(db, sample)


@router.post("/preview")
def preview_sample(
    project_id: UUID4, data: SamplePreviewRequest, db: DBSession, _: ProjectViewer
) -> SamplePreview:
    """What rules would hold before they are saved, with their statistics and
    the survey items counted for the editor. A POST for a read: the rules are
    a document."""
    sample = (
        db.samples.get(project_id, data.sample_id)
        if data.sample_id is not None
        else None
    )
    return sample_service.preview(db, project_id, data.rules, sample)


@router.get("/{sample_id}")
def get_sample(
    project_id: UUID4, sample_id: UUID4, db: DBSession, _: ProjectViewer
) -> SamplePublic:
    return sample_service.sample_public(db, db.samples.get(project_id, sample_id))


@router.get("/{sample_id}/stats")
def get_sample_stats(
    project_id: UUID4, sample_id: UUID4, db: DBSession, _: ProjectViewer
) -> SampleStats:
    """How the sample comes to its size, and who it holds by type, status,
    language, guide version and date. Its own route rather than part of
    `SamplePublic`, which is listed once per sample."""
    return sample_service.stats(db, db.samples.get(project_id, sample_id))


@router.patch("/{sample_id}")
def update_sample(
    project_id: UUID4,
    sample_id: UUID4,
    data: SampleUpdate,
    db: DBSession,
    _: ProjectEditor,
) -> SamplePublic:
    sample = db.samples.update(project_id, sample_id, data)
    return sample_service.sample_public(db, sample)


@router.delete("/{sample_id}", status_code=204)
def delete_sample(
    project_id: UUID4, sample_id: UUID4, db: DBSession, _: ProjectEditor
) -> None:
    db.samples.delete(project_id, sample_id)


@router.put("/{sample_id}/default")
def set_default_sample(
    project_id: UUID4, sample_id: UUID4, db: DBSession, _: ProjectEditor
) -> SamplePublic:
    """Make this the sample analysis views fall back to."""
    sample = db.samples.set_default(project_id, sample_id)
    return sample_service.sample_public(db, sample)


@router.post("/{sample_id}/freeze")
def freeze_sample(
    project_id: UUID4, sample_id: UUID4, db: DBSession, _: ProjectEditor
) -> SamplePublic:
    """Hold the interviews the rules match now, whatever arrives later. Pins
    still apply on top, and can still change."""
    return sample_service.freeze(db, project_id, sample_id)


@router.delete("/{sample_id}/freeze")
def unfreeze_sample(
    project_id: UUID4, sample_id: UUID4, db: DBSession, _: ProjectEditor
) -> SamplePublic:
    """Go back to the rules: the snapshot is dropped, the pins kept."""
    sample = db.samples.unfreeze(project_id, sample_id)
    return sample_service.sample_public(db, sample)


@router.put("/{sample_id}/overrides/{interview_id}")
def pin_interview(
    project_id: UUID4,
    sample_id: UUID4,
    interview_id: UUID4,
    data: SampleOverrideRequest,
    db: DBSession,
    _: ProjectEditor,
) -> SamplePublic:
    """Pin one interview into the sample, or out of it, whatever the rules say."""
    sample = db.samples.set_override(project_id, sample_id, interview_id, data.included)
    return sample_service.sample_public(db, sample)


@router.delete("/{sample_id}/overrides/{interview_id}")
def unpin_interview(
    project_id: UUID4,
    sample_id: UUID4,
    interview_id: UUID4,
    db: DBSession,
    _: ProjectEditor,
) -> SamplePublic:
    """Let the rules decide about this interview again."""
    sample = db.samples.clear_override(project_id, sample_id, interview_id)
    return sample_service.sample_public(db, sample)


@router.get("/{sample_id}/interviews")
def list_sample_interviews(
    project_id: UUID4,
    sample_id: UUID4,
    db: DBSession,
    _: ProjectViewer,
    page: Annotated[OffsetParams, Query()],
    outside: bool = False,
) -> PaginatedResponse[SampleInterview]:
    """The interviews the sample holds, oldest first; with `outside`, the
    project's interviews it does not hold, to pin in from."""
    return sample_service.members(
        db,
        db.samples.get(project_id, sample_id),
        page.offset,
        page.limit,
        outside=outside,
    )
