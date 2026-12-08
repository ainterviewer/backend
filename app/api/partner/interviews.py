from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query

from ...db.repositories.partner import PartnerRepository
from ...dependencies import DBSession, InterviewsReadKey, TranscriptsReadKey
from ...schemas.common import OffsetParams, PaginatedResponse
from ...schemas.partner import (
    ApiKeyScopeError,
    PartnerError,
    PartnerInterviewParams,
    PartnerInterviewPublic,
    PartnerTranscriptPublic,
)
from ...services.partner.transcripts import build_transcript

router = APIRouter(
    prefix="/interviews",
    tags=["interviews"],
    responses={403: {"model": ApiKeyScopeError, "description": "Missing scope"}},
)

NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"model": PartnerError, "description": "No such interview in the key's folder"}
}


def _not_found() -> HTTPException:
    # The same for an interview of another folder as for one that does not
    # exist: a key learns nothing about what is outside its folder.
    return HTTPException(404, "Interview not found")


@router.get("")
def list_interviews(
    key: InterviewsReadKey,
    db: DBSession,
    params: Annotated[PartnerInterviewParams, Query()],
    page: Annotated[OffsetParams, Query()],
) -> PaginatedResponse[PartnerInterviewPublic]:
    """The folder's interviews, by when they last changed, oldest first.

    Distributed interviews unless `type` says otherwise. To catch up on
    webhooks missed during an outage, pass the time of the last event
    received as `updated_since`."""
    return PartnerRepository(db.session, key.folder_id).list_interviews(params, page)


@router.get("/{interview_id}", responses=NOT_FOUND)
def get_interview(
    interview_id: UUID, key: InterviewsReadKey, db: DBSession
) -> PartnerInterviewPublic:
    interview = PartnerRepository(db.session, key.folder_id).get_interview(interview_id)
    if interview is None:
        raise _not_found()
    return interview


@router.get("/{interview_id}/transcript", responses=NOT_FOUND)
def get_transcript(
    interview_id: UUID, key: TranscriptsReadKey, db: DBSession
) -> PartnerTranscriptPublic:
    """What was said, turn by turn. Needs `transcripts:read`."""
    found = PartnerRepository(db.session, key.folder_id).transcript(interview_id)
    if found is None:
        raise _not_found()
    return build_transcript(*found)
