from fastapi import APIRouter, Depends

from . import content
from .interviews import ai, transcription
from .origin import require_own_origin

# On the router, not on each endpoint, so a new socket cannot be added
# without it.
router = APIRouter(dependencies=[Depends(require_own_origin)])

router.include_router(ai.router)
router.include_router(transcription.router)
router.include_router(content.router)
