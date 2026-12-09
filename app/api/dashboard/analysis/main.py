from fastapi import APIRouter

from . import codes, comments, embeddings, monitoring, report, samples

router = APIRouter(tags=["analysis"])

router.include_router(codes.router)
router.include_router(comments.router)
router.include_router(embeddings.router)
router.include_router(monitoring.router)
router.include_router(report.router)
router.include_router(samples.router)
