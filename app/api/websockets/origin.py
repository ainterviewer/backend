"""Which pages may open the app's websockets.

CORS covers HTTP only: a browser opens a websocket to any host from any page,
sends that host's cookies with the handshake when their SameSite allows it, and
leaves it to the server to look at ``Origin``. Without this check the cookies'
``SameSite=Lax`` is all that stops another site from opening ``/ws/ai`` with a
respondent's ``interview_token`` and reading their interview, or a content room
with an editor's ``access_token``. A cookie attribute is a policy for sending
cookies, not for who may talk to the server, so the server checks it itself.

The app's own pages are served from ``public_url``, and only they open sockets.
A handshake without ``Origin`` is let through: browsers always send one, so it
comes from a server-side client (the synthetic interviews in
``app/services/synthesize``), which holds no respondent's cookies.
"""

from urllib.parse import urlsplit

from fastapi import WebSocket, WebSocketException, status
from uvicorn.config import logger

from ...settings import app_settings

_LOOPBACK = {"localhost", "127.0.0.1", "[::1]"}


def _scheme_and_host(url: str) -> tuple[str, str | None]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname


def origin_allowed(origin: str | None, public_url: str) -> bool:
    """Whether a page at `origin` may open a websocket to an app served at
    `public_url`.

    A development `public_url` on a loopback host admits any loopback origin,
    whatever its port and spelling: worktrees run their own frontend on
    another port, and `localhost` and `127.0.0.1` reach the same dev server.
    Nothing but the developer's own machine can serve such a page.
    """
    if origin is None:
        return True
    if origin.rstrip("/") == public_url.rstrip("/"):
        return True
    public_scheme, public_host = _scheme_and_host(public_url)
    scheme, host = _scheme_and_host(origin)
    return (
        public_host in _LOOPBACK
        and host in _LOOPBACK
        and scheme in ("http", "https")
        and public_scheme in ("http", "https")
    )


async def require_own_origin(websocket: WebSocket) -> None:
    """Refuse a handshake from another site's page.

    Refused before accepting, so the browser sees a failed handshake (HTTP
    403) and the page gets no socket at all. The close codes the endpoints
    send after accepting exist so the app's own pages can recover; a foreign
    page has nothing to recover.
    """
    origin = websocket.headers.get("origin")
    if origin_allowed(origin, app_settings.app.public_url):
        return
    logger.warning("Refusing websocket %s from origin %s", websocket.url.path, origin)
    raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)
