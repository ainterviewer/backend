"""The analysis > report page; see `app.services.analysis.report`."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import UUID4

from ....dependencies import DBSession, ProjectViewer, UserToken, require_preview
from ....schemas.monitoring import ItemDistributionParams, ItemDistributions
from ....services.analysis.report import item_distributions
from ....types import PreviewFeature

# The report page is a preview feature; see `require_preview`.
router = APIRouter(
    prefix="/report",
    tags=["report"],
    dependencies=[Depends(require_preview(PreviewFeature.REPORT))],
)


@router.get(
    "/projects/{project_id}/item-distributions",
    description="Get the distribution of answers to each question of a project's interview guide",
)
def get_project_item_distributions(
    project_id: UUID4,
    db: DBSession,
    jwt: UserToken,
    _: ProjectViewer,
    params: Annotated[ItemDistributionParams, Query()],
) -> ItemDistributions:
    # NOTE: a plain `def` on purpose -- see the note in `monitoring.py`. The
    # session is synchronous, so an `async def` would block the event loop for
    # the duration of every query.
    return item_distributions(db.session, project_id, params)
