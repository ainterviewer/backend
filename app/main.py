# TODO: Fully implement suggestions from this guide, both in creation of the
# SDK and afterwards implement it in frontend
# https://fastapi.tiangolo.com/advanced/generate-clients/#custom-generate-unique-id-function
import gc
import logging
from contextlib import asynccontextmanager

import rich.console
import rich.logging
import rich.theme
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from . import __version__
from .api import main as api
from .api.partner import main as partner_api
from .api.websockets import main as websockets
from .db.crud import InterviewDataBase
from .dependencies import engine
from .errors import add_error_handlers
from .services.embeddings.worker import embedding_worker
from .services.webhooks.dispatcher import webhook_dispatcher
from .settings import app_secrets, app_settings

# =========== #
# Init Logger #
# =========== #

custom_theme = rich.theme.Theme(
    {
        "info": "cyan",
        "warning": "yellow",
        "error": "bold red",
        "critical": "bold white on red",
    }
)
console = rich.console.Console(theme=custom_theme)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

rich_handler = rich.logging.RichHandler(
    console=console,
    show_time=True,
    show_path=False,
    rich_tracebacks=True,
    tracebacks_show_locals=True,
)

rich_handler.setFormatter(logging.Formatter(" %(message)s"))
logger.addHandler(rich_handler)

# ============ #
# Init FastAPI #
# ============ #


@asynccontextmanager
async def lifespan(app: FastAPI):
    with Session(engine) as session:
        db = InterviewDataBase(session)
        db.on_startup()

    # No-op unless embedding is enabled and has an endpoint.
    await embedding_worker.start()
    # No-op unless [services.webhooks] enabled; with no endpoints it only
    # polls an empty queue.
    await webhook_dispatcher.start()

    # Leave what startup made -- modules, settings, the app -- out of every
    # later collection. A full collection walks every object the collector
    # tracks, ~800k of them here, which took half a second on the event loop
    # each time a content room closed and collected its cycles (`rooms.py`).
    # Collect once first, so startup's garbage is not kept for good.
    gc.collect()
    gc.freeze()

    yield

    await webhook_dispatcher.stop()
    await embedding_worker.stop()

    with Session(engine) as session:
        db = InterviewDataBase(session)
        db.on_shutdown()
    engine.dispose()


app = FastAPI(
    title="AInterviewer",
    version=__version__,
    lifespan=lifespan,
    servers=[{"url": "/"}],
)

# Middleware
app.add_middleware(
    SessionMiddleware,
    secret_key=app_secrets.session_secret_key.get_secret_value(),
    max_age=6000,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        app_settings.app.public_url,
        app_settings.app.website_url,
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # The content's revision, which editors send back as If-Match.
    expose_headers=["ETag"],
)


add_error_handlers(app)


# Routers
app.include_router(api.router)
app.include_router(websockets.router)
# The partner API, with its own OpenAPI document (app/api/partner/main.py).
app.mount("/api/v1", partner_api.app)

if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=app_settings.app.api_port,
        reload=True,
        reload_dirs=["."],
        reload_includes=["*.html", "*.jinja", "*.yaml"],
        reload_excludes=["test_*.py"],
    )
