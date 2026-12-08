"""The dashboard's management of a folder's API keys and webhooks
(`app/api/dashboard/integrations.py`): folder admins with the `partner_api`
preview only, and nothing of another folder."""

import socket
import uuid

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.dashboard import integrations
from app.auth import AuthToken
from app.db.crud import InterviewDataBase
from app.db.sqlite import register_sqlite
from app.db.tables import (
    CollaboratorTable,
    ProjectFolderTable,
    ProjectTable,
    UserTable,
    WebhookDeliveryTable,
)
from app.dependencies import ResourceRoleChecker, ScopeChecker, get_db
from app.main import app
from app.services.webhooks import urls
from app.types import CollaboratorRole, DeliveryStatus, PreviewFeature, Scope
from tests.helpers import create_schema

PUBLIC = "93.184.215.14"


# ── Every route ────────────────────────────────────────────────────────────


def _routes() -> list[APIRoute]:
    # The leaf router: `include_router` keeps sub-routers lazy, so this is
    # where every route is visible (see test_endpoint_authorization.py).
    return [r for r in integrations.router.routes if isinstance(r, APIRoute)]


def _calls(dependant):
    for dependency in dependant.dependencies:
        yield dependency.call
        yield from _calls(dependency)


def test_there_are_routes_to_check():
    assert len(_routes()) >= 9


@pytest.mark.parametrize("route", _routes(), ids=lambda r: f"{min(r.methods)} {r.path}")
def test_every_route_is_for_folder_admins_with_the_preview(route):
    calls = list(_calls(route.dependant))
    assert route.path.startswith("/folders/{folder_id}/")
    assert any(
        isinstance(call, ResourceRoleChecker)
        and call.resource_type == "folder"
        and call.required_role == CollaboratorRole.ADMIN
        for call in calls
    )
    # `UserToken`, which refuses demo accounts.
    assert any(
        isinstance(call, ScopeChecker) and call.required_scope == Scope.USER
        for call in calls
    )
    assert any(
        getattr(call, "__qualname__", "").startswith("require_preview")
        for call in calls
    )


# ── Behaviour ──────────────────────────────────────────────────────────────


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    register_sqlite(engine)
    create_schema(engine)
    session = Session(engine)
    admin = UserTable(email="admin@example.com", password="x", first_name="A")
    editor = UserTable(email="editor@example.com", password="x", first_name="E")
    folder = ProjectFolderTable(title="mine")
    other = ProjectFolderTable(title="theirs")
    project = ProjectTable(title="p", folder=folder, owner=admin)
    elsewhere = ProjectTable(title="q", folder=other, owner=admin)
    session.add_all([admin, editor, folder, other, project, elsewhere])
    session.flush()
    session.add_all(
        [
            CollaboratorTable(
                folder_id=folder.id, user_id=admin.id, role=CollaboratorRole.ADMIN
            ),
            CollaboratorTable(
                folder_id=folder.id, user_id=editor.id, role=CollaboratorRole.EDITOR
            ),
        ]
    )
    session.commit()

    # Every host resolves to a public address unless a test says otherwise.
    monkeypatch.setattr(
        urls.socket,
        "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 443))],
    )
    app.dependency_overrides[get_db] = lambda: InterviewDataBase(session)
    client = TestClient(app)

    def sign_in(user, scope=Scope.USER, preview=True):
        features = [PreviewFeature.PARTNER_API] if preview else []
        client.cookies.set(
            "access_token",
            AuthToken(user_id=user.id, scope=scope, preview_features=features).encode(),
        )

    sign_in(admin)
    yield {
        "client": client,
        "session": session,
        "db": InterviewDataBase(session),
        "admin": admin,
        "editor": editor,
        "folder": folder,
        "other": other,
        "project": project,
        "elsewhere": elsewhere,
        "sign_in": sign_in,
        "keys": f"/api/folders/{folder.id}/api-keys",
        "hooks": f"/api/folders/{folder.id}/webhooks",
    }
    app.dependency_overrides.clear()
    session.close()


def test_an_admin_issues_a_key_that_is_shown_once(env):
    client = env["client"]
    created = client.post(
        env["keys"], json={"name": "Panel", "scopes": ["interviews:read"]}
    )
    assert created.status_code == 201
    raw = created.json()["key"]
    assert raw.startswith(created.json()["prefix"])
    assert created.json()["created_by_id"] == str(env["admin"].id)

    listed = client.get(env["keys"])
    assert [key["name"] for key in listed.json()] == ["Panel"]
    assert raw not in listed.text
    assert "key" not in listed.json()[0]

    # The key works on the partner API.
    from app.api.partner import main as partner_api

    partner_api.app.dependency_overrides[get_db] = app.dependency_overrides[get_db]
    try:
        me = client.get("/api/v1/me", headers={"Authorization": f"Bearer {raw}"})
    finally:
        partner_api.app.dependency_overrides.clear()
    assert me.status_code == 200


def test_a_key_never_expires_only_when_asked(env):
    client = env["client"]
    default = client.post(
        env["keys"], json={"name": "a", "scopes": ["interviews:read"]}
    )
    never = client.post(
        env["keys"],
        json={"name": "b", "scopes": ["interviews:read"], "expires_in_days": None},
    )
    assert default.json()["expires_at"] is not None
    assert never.json()["expires_at"] is None


def test_a_key_needs_a_scope(env):
    response = env["client"].post(env["keys"], json={"name": "a", "scopes": []})
    assert response.status_code == 422


def test_revoking_a_key(env):
    client = env["client"]
    key_id = client.post(
        env["keys"], json={"name": "a", "scopes": ["interviews:read"]}
    ).json()["id"]
    revoked = client.post(f"{env['keys']}/{key_id}/revoke", json={"reason": "leaked"})
    assert revoked.status_code == 200
    assert revoked.json()["revoked_reason"] == "leaked"
    assert revoked.json()["revoked_at"] is not None


def test_a_key_of_another_folder_reads_as_missing(env):
    _, raw = env["db"].api_keys.create_key(
        env["other"].id, "theirs", ["interviews:read"], expires_at=None
    )
    [theirs] = env["db"].api_keys.list_keys(env["other"].id)
    response = env["client"].post(f"{env['keys']}/{theirs.id}/revoke", json={})
    assert response.status_code == 404
    assert env["db"].api_keys.authenticate(raw) is not None


@pytest.mark.parametrize("who", ["editor", "no preview", "demo"])
def test_only_admins_with_the_preview_manage_integrations(env, who):
    if who == "editor":
        env["sign_in"](env["editor"])
    elif who == "no preview":
        env["sign_in"](env["admin"], preview=False)
    else:
        env["sign_in"](env["admin"], scope=Scope.DEMO)
    client = env["client"]

    for response in (
        client.get(env["keys"]),
        client.post(env["keys"], json={"name": "a", "scopes": ["interviews:read"]}),
        client.get(env["hooks"]),
        client.post(env["hooks"], json={"url": "https://partner.example/hook"}),
    ):
        assert response.status_code == 403, response.text
    expected = {
        "editor": None,
        "no preview": "preview_features_required",
        "demo": "demo_restricted",
    }[who]
    assert response.json()["code"] == expected


# ── Webhooks ───────────────────────────────────────────────────────────────


def _create(env, **body):
    body.setdefault("url", "https://partner.example/hook")
    return env["client"].post(env["hooks"], json=body)


def test_creating_a_webhook_shows_its_secret_once(env):
    created = _create(env, events=["interview.completed"])
    assert created.status_code == 201
    secret = created.json()["secret"]
    assert secret.startswith("whsec_")
    assert created.json()["secret_preview"] == f"…{secret[-4:]}"

    listed = env["client"].get(env["hooks"])
    assert secret not in listed.text
    assert "secret" not in listed.json()[0]
    assert listed.json()[0]["events"] == ["interview.completed"]


@pytest.mark.parametrize(
    "url", ["http://partner.example/hook", "https://user:pw@partner.example/hook"]
)
def test_an_unsafe_url_is_refused(env, url):
    response = _create(env, url=url)
    assert response.status_code == 400
    assert response.json()["code"] == "webhook_url_invalid"


def test_a_host_resolving_to_a_private_address_is_refused(env, monkeypatch):
    monkeypatch.setattr(
        urls.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))
        ],
    )
    response = _create(env)
    assert response.status_code == 400
    assert response.json()["code"] == "webhook_url_invalid"


def test_projects_must_be_the_folders(env):
    assert _create(env, project_ids=[str(env["project"].id)]).status_code == 201
    response = _create(env, project_ids=[str(env["elsewhere"].id)])
    assert response.status_code == 404


def test_updating_a_webhook(env):
    client = env["client"]
    hook = _create(env).json()
    url = f"{env['hooks']}/{hook['id']}"

    disabled = client.patch(url, json={"enabled": False})
    assert disabled.json()["enabled"] is False
    assert disabled.json()["disabled_reason"] == "Disabled by a folder admin"

    endpoint = env["db"].webhooks.get_endpoint(env["folder"].id, uuid.UUID(hook["id"]))
    assert endpoint is not None
    endpoint.consecutive_failures = 7
    env["session"].commit()
    enabled = client.patch(url, json={"enabled": True, "description": "Panel"})
    assert enabled.json()["enabled"] is True
    assert enabled.json()["consecutive_failures"] == 0
    assert enabled.json()["disabled_reason"] is None
    assert enabled.json()["description"] == "Panel"
    # Fields left out stay as they were; null clears.
    cleared = client.patch(url, json={"description": None})
    assert cleared.json()["description"] is None
    assert cleared.json()["url"] == hook["url"]

    refused = client.patch(url, json={"url": "http://partner.example"})
    assert refused.status_code == 400


def test_test_deliveries_retries_and_deletion(env):
    client, session = env["client"], env["session"]
    hook = _create(env).json()
    url = f"{env['hooks']}/{hook['id']}"

    test = client.post(f"{url}/test")
    assert test.status_code == 201
    assert test.json()["status"] == "pending"
    assert test.json()["payload"]["event"] == "interview.completed"

    page = client.get(f"{url}/deliveries").json()
    assert page["total"] == 1
    delivery_id = page["items"][0]["id"]

    not_failed = client.post(f"{url}/deliveries/{delivery_id}/retry")
    assert not_failed.status_code == 409

    delivery = session.scalar(select(WebhookDeliveryTable))
    assert delivery is not None
    delivery.status, delivery.attempts = DeliveryStatus.FAILED, 8
    session.commit()
    retried = client.post(f"{url}/deliveries/{delivery_id}/retry")
    assert retried.status_code == 200
    assert retried.json()["status"] == "pending"
    assert retried.json()["attempts"] == 0

    assert client.delete(url).status_code == 204
    assert client.get(env["hooks"]).json() == []
    assert session.scalar(select(WebhookDeliveryTable)) is None


def test_a_webhook_of_another_folder_reads_as_missing(env):
    theirs = env["db"].webhooks.create_endpoint(
        env["other"].id, "https://their.example", ["interview.completed"]
    )
    client = env["client"]
    url = f"{env['hooks']}/{theirs.id}"
    for response in (
        client.patch(url, json={"enabled": False}),
        client.delete(url),
        client.post(f"{url}/test"),
        client.get(f"{url}/deliveries"),
    ):
        assert response.status_code == 404
    env["session"].refresh(theirs)
    assert theirs.enabled
