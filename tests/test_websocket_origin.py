"""Only the app's own pages may open its websockets."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.websockets import main as websockets
from app.api.websockets.origin import origin_allowed
from app.settings import app_settings

PUBLIC = "https://app.ainterviewer.dk"


@pytest.mark.parametrize(
    "origin",
    [None, PUBLIC, PUBLIC + "/"],
)
def test_admits_its_own_pages_and_clients_without_an_origin(origin):
    assert origin_allowed(origin, PUBLIC)


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "https://kupsych.eu.qualtrics.com",
        "http://app.ainterviewer.dk",
        "https://app.ainterviewer.dk.evil.example",
        "https://ainterviewer.dk",
        "http://localhost:5173",
        "null",
    ],
)
def test_refuses_other_pages(origin):
    assert not origin_allowed(origin, PUBLIC)


@pytest.mark.parametrize(
    "origin",
    ["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:5180"],
)
def test_a_loopback_public_url_admits_any_loopback_page(origin):
    assert origin_allowed(origin, "http://localhost:5173")


def test_a_loopback_public_url_still_refuses_other_hosts():
    assert not origin_allowed("https://evil.example", "http://localhost:5173")


SOCKETS = [
    "/ws/ai",
    "/ws/transcribe",
    "/ws/content/00000000-0000-4000-8000-000000000000/guide",
]


@pytest.fixture
def app_client(monkeypatch):
    monkeypatch.setattr(app_settings.app, "public_url", PUBLIC)
    app = FastAPI()
    app.include_router(websockets.router)
    return TestClient(app)


def _close_code(client, path, origin):
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect(path, headers={"origin": origin}) as ws,
    ):
        ws.receive_text()
    return closed.value.code


@pytest.mark.parametrize("path", SOCKETS)
def test_every_socket_refuses_another_site(app_client, path):
    assert _close_code(app_client, path, "https://evil.example") == 1008


@pytest.mark.parametrize("path", SOCKETS)
def test_every_socket_lets_its_own_pages_through_to_authentication(app_client, path):
    # No cookie, so the endpoint itself turns it away: as signed out, not as
    # a foreign page.
    assert _close_code(app_client, path, PUBLIC) == 4401
