"""The codebook, and the codings made with it.

The codebook is read and written whole (`GET`/`PUT .../codebook`), because it
is edited whole: one drag re-parents a branch and reseats two sets of
siblings. Codes carry client-supplied ids, so a save is a diff and a code that
survives keeps its codings -- see `AnalysisRepository.save_codebook`.

A coding is one application of one code to one passage, by one coder. Editing
and deleting one is the author's, plus whoever moderates the project.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import UUID4
from sqlalchemy.exc import NoResultFound

from ....dependencies import (
    DBSession,
    DemoToken,
    ProjectAnnotator,
    ProjectEditor,
    ProjectViewer,
    UserToken,
    require_preview,
)
from ....schemas.analysis import (
    CodebookPublic,
    CodebookReplace,
    CodingCreate,
    CodingLookupRequest,
    CodingPublic,
    FilteredMessagesRequest,
)
from ....schemas.common import OffsetParams
from ....schemas.interviews import MessagePublic
from ....services.analysis.samples import sample_scope
from ....types import PreviewFeature

router = APIRouter()

# Gates the routes only the Analysis pages use, which also take `UserToken`:
# analysis is closed to demo accounts. Reading the codebook and reading, adding
# and editing codings stay open to both: the interview transcript page, which
# is not a preview feature and which demo accounts use, codes messages through
# them.
_codebook_preview = [Depends(require_preview(PreviewFeature.CODEBOOK))]


def _require_modify_rights(
    db: DBSession, project_id: UUID4, coding_id: UUID4, jwt: DemoToken
) -> None:
    """Its author, or somebody who moderates the project.

    The role check on the endpoint has already established that the caller is
    on this project at all -- which is why a coding made by a collaborator who
    has since been removed is no longer theirs to edit. This decides who among
    the project's own people may act on another member's coding.
    """
    try:
        allowed = db.analysis.can_modify_coding(
            project_id, coding_id, jwt.user_id, jwt.scope
        )
    except NoResultFound:
        raise HTTPException(404, detail="Coding not found")

    if not allowed:
        raise HTTPException(403, detail="Not allowed to modify this coding")


@router.get("/projects/{project_id}/analysis/codebook")
async def get_codebook(
    project_id: UUID4,
    db: DBSession,
    jwt: DemoToken,
    _: ProjectViewer,
) -> CodebookPublic:
    return db.analysis.get_codebook(project_id)


@router.put("/projects/{project_id}/analysis/codebook", dependencies=_codebook_preview)
async def save_codebook(
    project_id: UUID4,
    codebook: CodebookReplace,
    db: DBSession,
    jwt: UserToken,
    _: ProjectEditor,
) -> CodebookPublic:
    return db.analysis.save_codebook(project_id, codebook)


@router.get(
    "/projects/{project_id}/analysis/codebook/counts", dependencies=_codebook_preview
)
def get_code_counts(
    project_id: UUID4,
    sample_id: UUID4,
    db: DBSession,
    jwt: UserToken,
    _: ProjectViewer,
) -> dict[UUID4, int]:
    """How many passages carry each code, in the analysis sample `sample_id`.
    Codes with none there are left out."""
    sample = sample_scope(db, project_id, sample_id)
    return db.analysis.count_codings_by_code(project_id, sample.ids)


@router.get("/projects/{project_id}/messages/{message_id}/codings")
async def get_message_codings(
    project_id: UUID4,
    message_id: UUID4,
    db: DBSession,
    jwt: DemoToken,
    _: ProjectViewer,
) -> list[CodingPublic]:
    try:
        return db.analysis.get_message_codings(project_id, message_id)
    except NoResultFound:
        raise HTTPException(404, detail="Message not found")


@router.post("/projects/{project_id}/analysis/codings/by-message")
async def get_codings_for_messages(
    project_id: UUID4,
    lookup: CodingLookupRequest,
    db: DBSession,
    jwt: DemoToken,
    _: ProjectViewer,
) -> dict[UUID4, list[CodingPublic]]:
    """The codings on a set of messages, keyed by message id.

    A POST for a read, like the filtered-message endpoints below: explore draws
    a page of results as turns from many interviews at once, and the ids of
    those turns are more than a query string should carry. Messages with no
    codings are left out.
    """
    return db.analysis.get_codings_for_messages(project_id, lookup.message_ids)


@router.post("/projects/{project_id}/messages/{message_id}/codings")
async def add_message_coding(
    project_id: UUID4,
    message_id: UUID4,
    coding: CodingCreate,
    db: DBSession,
    jwt: DemoToken,
    _: ProjectAnnotator,
) -> CodingPublic:
    """Code a passage. The coder is the caller, never the payload."""
    try:
        return db.analysis.add_message_coding(
            project_id, message_id, jwt.user_id, coding
        )
    except NoResultFound as error:
        raise HTTPException(404, detail=str(error))


@router.put("/projects/{project_id}/analysis/codings/{coding_id}")
async def update_message_coding(
    project_id: UUID4,
    coding_id: UUID4,
    coding: CodingCreate,
    db: DBSession,
    jwt: DemoToken,
    _: ProjectAnnotator,
) -> CodingPublic:
    _require_modify_rights(db, project_id, coding_id, jwt)
    try:
        return db.analysis.update_message_coding(project_id, coding_id, coding)
    except NoResultFound as error:
        raise HTTPException(404, detail=str(error))


@router.delete("/projects/{project_id}/analysis/codings/{coding_id}")
async def delete_message_coding(
    project_id: UUID4,
    coding_id: UUID4,
    db: DBSession,
    jwt: DemoToken,
    _: ProjectAnnotator,
):
    _require_modify_rights(db, project_id, coding_id, jwt)
    db.analysis.delete_message_coding(project_id, coding_id)


def _question_ids(
    db: DBSession, project_id: UUID4, questions: list[tuple[int, int]] | None
) -> set[UUID4] | None:
    """The questions at the places a filter names in the current guide; None,
    no filter, where it names none."""
    if not questions:
        return None
    return db.projects.places(project_id).question_ids(questions)


@router.post("/analysis/{project_id}/messages/count", dependencies=_codebook_preview)
def get_filtered_messages_count(
    project_id: UUID4,
    filters: FilteredMessagesRequest,
    db: DBSession,
    jwt: UserToken,
    _: ProjectViewer,
) -> int:
    return db.analysis.count_filtered_messages(
        project_id,
        sample_scope(db, project_id, filters.sample_id).ids,
        code_ids=filters.code_ids,
        search_text=filters.search_text,
        exact_match=filters.exact_match,
        case_sensitive=filters.case_sensitive,
        question_ids=_question_ids(db, project_id, filters.questions),
    )


@router.post("/analysis/{project_id}/messages", dependencies=_codebook_preview)
def get_filtered_messages(
    project_id: UUID4,
    filters: FilteredMessagesRequest,
    db: DBSession,
    jwt: UserToken,
    _: ProjectViewer,
    page: Annotated[OffsetParams, Query()],
) -> list[MessagePublic]:
    return db.analysis.get_filtered_messages(
        project_id,
        sample_scope(db, project_id, filters.sample_id).ids,
        offset=page.offset,
        limit=page.limit,
        code_ids=filters.code_ids,
        search_text=filters.search_text,
        exact_match=filters.exact_match,
        case_sensitive=filters.case_sensitive,
        question_ids=_question_ids(db, project_id, filters.questions),
        include_previous_on_user=filters.include_previous_on_user,
    )


@router.post(
    "/analysis/{project_id}/interviews/{interview_id}/messages/{message_id}/context_before",
    dependencies=_codebook_preview,
)
async def get_message_context_before(
    project_id: UUID4,
    interview_id: UUID4,
    message_id: UUID4,
    db: DBSession,
    jwt: UserToken,
    _: ProjectViewer,
) -> list[MessagePublic]:
    return db.analysis.get_message_context(
        project_id,
        interview_id,
        message_id,
        context_before=True,
    )


@router.post(
    "/analysis/{project_id}/interviews/{interview_id}/messages/{message_id}/context_after",
    dependencies=_codebook_preview,
)
async def get_message_context_after(
    project_id: UUID4,
    interview_id: UUID4,
    message_id: UUID4,
    db: DBSession,
    jwt: UserToken,
    _: ProjectViewer,
) -> list[MessagePublic]:
    return db.analysis.get_message_context(
        project_id,
        interview_id,
        message_id,
        context_after=True,
    )
