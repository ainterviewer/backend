"""The partner API: `/api/v1`, for machines holding an API key.

Its own FastAPI application, mounted on the main one (`app/main.py`), so it
has its own OpenAPI document at `/api/v1/openapi.json` and its routes stay
out of the dashboard's: the frontend never generates a client for them, and
partners get a spec with nothing in it they cannot call. `/v1` leaves room
for a `/v2` when the contract has to break.

Every route authenticates with `ApiKeyChecker` (app/dependencies.py) and
reads through `PartnerRepository`, which is fixed to the key's folder.
"""

from typing import Any

from fastapi import FastAPI

from ...errors import add_error_handlers
from ...schemas.partner import PartnerError, PartnerRateLimitedError
from . import interviews, keys

#: What every route can answer, beside its own errors and FastAPI's 422.
RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": PartnerError, "description": "Missing or invalid API key"},
    429: {"model": PartnerRateLimitedError, "description": "Too Many Requests"},
}

app = FastAPI(
    title="AInterviewer Partner API",
    version="1",
    description=(
        "Read a folder's interviews with an API key: `Authorization: Bearer aik_...`."
    ),
    # The docs pages and the spec are served under the mount, /api/v1.
    openapi_url="/openapi.json",
    docs_url="/docs",
    redoc_url=None,
)
add_error_handlers(app)

app.include_router(keys.router, responses=RESPONSES)
app.include_router(interviews.router, responses=RESPONSES)
