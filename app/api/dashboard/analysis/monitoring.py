from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import UUID4

from ....dependencies import DBSession, ProjectViewer, UserToken
from ....schemas.monitoring import MonitoringParams, MonitoringStats
from ....services.analysis.monitoring import monitoring_stats

router = APIRouter(prefix="/monitoring", tags=["monitoring"])


@router.get(
    "/projects/{project_id}/stats",
    description="Get monitoring statistics for a project's interviews",
)
def get_project_monitoring_stats(
    project_id: UUID4,
    db: DBSession,
    jwt: UserToken,
    _: ProjectViewer,
    params: Annotated[MonitoringParams, Query()],
) -> MonitoringStats:
    # NOTE: this endpoint is a plain `def` on purpose. The session is a
    # synchronous SQLAlchemy session, so running it as `async def` would block
    # the event loop for the whole duration of every query. As a sync endpoint
    # FastAPI runs it in a threadpool instead.
    return monitoring_stats(db.session, project_id, params)
