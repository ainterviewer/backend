"""The partner API (`/api/v1`): keys, scopes, folder isolation, and what it
serves. The scope split and the folder boundary are the security promise of
the whole thing, so they are tested directly rather than inferred."""

import datetime
import json
import os
import uuid
from pathlib import Path
from typing import get_args

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ainterviewer.interview_guides import InterviewGuide, Question, QuestionSection
from ainterviewer.interview_guides.survey_items import CheckboxItem, RankingItem
from ainterviewer.types import InterviewEndReason, InterviewStatus, MessageRole
from ainterviewer.utils import now
from app import dependencies, ratelimit
from app.api.partner import main as partner_api
from app.db.crud import InterviewDataBase
from app.db.sqlite import register_sqlite
from app.db.tables import (
    ApiKeyTable,
    InterviewTable,
    MessageTable,
    ProjectFolderTable,
    ProjectTable,
    UserTable,
)
from app.dependencies import get_db
from app.main import app
from app.ratelimit import MemoryRateLimiter
from app.schemas.partner import PartnerErrorCode
from app.settings import app_settings
from app.types import ApiScope, ErrorCode, InterviewType
from tests.helpers import create_schema

ALL_SCOPES = list(ApiScope)
SNAPSHOT = Path(__file__).parent / "snapshots" / "partner_openapi.json"

SECTION = QuestionSection(
    description="Habits",
    questions=[
        Question(main_question="How do you shop?"),
        Question(
            main_question="What do you buy?",
            survey_item=CheckboxItem(options=["Bread", "Milk, whole", "Eggs"]),
        ),
        Question(
            main_question="Rank these",
            survey_item=RankingItem(options=["Price", "Quality"]),
        ),
    ],
)
GUIDE = InterviewGuide(question_sections=[SECTION])
SHOP, BUY, RANK = (question.id for question in SECTION.questions)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    register_sqlite(engine)
    create_schema(engine)
    session = Session(engine)
    user = UserTable(email="a@example.com", password="x", first_name="A")
    folder = ProjectFolderTable(title="mine")
    other_folder = ProjectFolderTable(title="theirs")
    project = ProjectTable(title="p", folder=folder, owner=user)
    sibling = ProjectTable(title="q", folder=folder, owner=user)
    elsewhere = ProjectTable(title="r", folder=other_folder, owner=user)
    session.add_all([user, folder, other_folder, project, sibling, elsewhere])
    session.commit()

    monkeypatch.setattr(ratelimit, "limiter", MemoryRateLimiter())
    monkeypatch.setattr(app_settings.rate_limit, "enabled", True)
    monkeypatch.setattr(dependencies, "_key_used", {})
    partner_api.app.dependency_overrides[get_db] = lambda: InterviewDataBase(session)
    db = InterviewDataBase(session)

    def key(scopes=ALL_SCOPES, folder_id=folder.id, **kwargs) -> str:
        kwargs.setdefault("expires_at", now() + datetime.timedelta(days=1))
        return db.api_keys.create_key(folder_id, "partner", scopes, **kwargs)[1]

    yield {
        "client": TestClient(app),
        "session": session,
        "db": db,
        "folder": folder,
        "other_folder": other_folder,
        "project": project,
        "sibling": sibling,
        "elsewhere": elsewhere,
        "key": key,
    }
    partner_api.app.dependency_overrides.clear()
    session.close()


def interview(session, project, **kwargs) -> uuid.UUID:
    kwargs.setdefault("type", InterviewType.DISTRIBUTED)
    row = InterviewTable(project=project, interview_guide=GUIDE, **kwargs)
    session.add(row)
    session.commit()
    return row.id


def bearer(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


# ── Keys ───────────────────────────────────────────────────────────────────


def test_a_valid_key_authenticates(env):
    raw = env["key"]([ApiScope.INTERVIEWS_READ])
    response = env["client"].get("/api/v1/me", headers=bearer(raw))
    assert response.status_code == 200
    body = response.json()
    assert body["folder_id"] == str(env["folder"].id)
    assert body["scopes"] == ["interviews:read"]
    assert raw.startswith(body["prefix"])
    assert raw not in response.text


def test_keys_are_tagged_and_stored_only_as_a_hash(env):
    raw = env["key"]()
    assert raw.startswith("aik_test_")
    [row] = env["session"].scalars(select(ApiKeyTable))
    assert raw not in (row.token_hash, row.prefix)


@pytest.mark.parametrize("case", ["missing", "unknown", "revoked", "expired"])
def test_every_bad_key_is_refused_the_same_way(env, case):
    raw = env["key"]()
    if case == "revoked":
        [row] = env["session"].scalars(select(ApiKeyTable))
        env["db"].api_keys.revoke(row.id, "leaked")
    elif case == "expired":
        raw = env["key"](expires_at=now() - datetime.timedelta(seconds=1))
    headers = {
        "missing": {},
        "unknown": bearer("aik_test_" + "x" * 43),
        "revoked": bearer(raw),
        "expired": bearer(raw),
    }[case]

    response = env["client"].get("/api/v1/me", headers=headers)

    assert response.status_code == 401
    assert response.json() == {
        "detail": "Missing or invalid API key.",
        "code": "api_key_invalid",
    }
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_a_key_without_expiry_keeps_working(env):
    raw = env["key"](expires_at=None)
    assert env["client"].get("/api/v1/me", headers=bearer(raw)).status_code == 200


def test_use_is_recorded_at_most_once_a_minute(env):
    raw = env["key"]()
    client, session = env["client"], env["session"]
    client.get("/api/v1/me", headers=bearer(raw))
    [row] = session.scalars(select(ApiKeyTable))
    first = row.last_used_at
    assert first is not None

    client.get("/api/v1/me", headers=bearer(raw))
    session.refresh(row)
    assert row.last_used_at == first


# ── Scopes ─────────────────────────────────────────────────────────────────


def test_interviews_read_alone_cannot_read_what_was_said(env):
    interview_id = interview(env["session"], env["project"])
    raw = env["key"]([ApiScope.INTERVIEWS_READ])
    client = env["client"]

    ok = client.get(f"/api/v1/interviews/{interview_id}", headers=bearer(raw))
    refused = client.get(
        f"/api/v1/interviews/{interview_id}/transcript", headers=bearer(raw)
    )

    assert ok.status_code == 200
    assert refused.status_code == 403
    assert refused.json()["code"] == "api_key_scope"
    assert refused.json()["missing"] == ["transcripts:read"]


def test_transcripts_read_alone_cannot_list_interviews(env):
    raw = env["key"]([ApiScope.TRANSCRIPTS_READ])
    response = env["client"].get("/api/v1/interviews", headers=bearer(raw))
    assert response.status_code == 403
    assert response.json()["missing"] == ["interviews:read"]


# ── Folder isolation ───────────────────────────────────────────────────────


def _partner_routes() -> list[tuple[str, str]]:
    # From the OpenAPI document rather than `app.routes`, which no longer
    # lists the routes of included routers (see `route_name_as_operation_id`).
    routes = [
        (method.upper(), path)
        for path, operations in partner_api.app.openapi()["paths"].items()
        for method in operations
    ]
    assert routes
    return routes


@pytest.mark.parametrize("route", _partner_routes(), ids=" ".join)
def test_no_route_reads_another_folders_interviews(env, route):
    """Over every route the partner app has, so a new one that forgets the
    folder fails here."""
    method, route_path = route
    session = env["session"]
    theirs = interview(
        session, env["elsewhere"], external_params={"pid": "THEIR-RESPONDENT"}
    )
    session.add(
        MessageTable(
            message_id=0,
            content="their secret",
            role=MessageRole.USER,
            interview_id=theirs,
            project_id=env["elsewhere"].id,
        )
    )
    session.commit()
    raw = env["key"]()

    path = route_path.replace("{interview_id}", str(theirs))
    response = env["client"].request(method, f"/api/v1{path}", headers=bearer(raw))

    if "{interview_id}" in route_path:
        assert response.status_code == 404
        assert response.json() == {"detail": "Interview not found", "code": None}
    else:
        assert response.status_code == 200
    assert str(theirs) not in response.text
    assert "THEIR-RESPONDENT" not in response.text
    assert "their secret" not in response.text


def test_an_interview_of_another_folder_reads_as_missing(env):
    raw = env["key"]()
    missing = env["client"].get(
        f"/api/v1/interviews/{uuid.uuid4()}", headers=bearer(raw)
    )
    theirs = interview(env["session"], env["elsewhere"])
    other = env["client"].get(f"/api/v1/interviews/{theirs}", headers=bearer(raw))
    assert missing.status_code == other.status_code == 404
    assert missing.json() == other.json()


# ── Rate limit ─────────────────────────────────────────────────────────────


def test_a_key_past_its_rate_is_answered_429(env, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(app_settings.rate_limit, "partner_api", "2/minute")
    raw, other = env["key"](), env["key"]()
    client = env["client"]

    assert client.get("/api/v1/me", headers=bearer(raw)).status_code == 200
    assert client.get("/api/v1/me", headers=bearer(raw)).status_code == 200
    response = client.get("/api/v1/me", headers=bearer(raw))

    assert response.status_code == 429
    assert response.json()["code"] == "rate_limited"
    assert int(response.headers["Retry-After"]) == response.json()["retry_after"]
    # Per key: another key of the same partner is unaffected.
    assert client.get("/api/v1/me", headers=bearer(other)).status_code == 200


# ── Listing ────────────────────────────────────────────────────────────────


def test_the_list_is_distributed_interviews_by_last_change(env):
    session, project = env["session"], env["project"]
    base = now()
    later = interview(session, project, created_at=base - datetime.timedelta(hours=1))
    earlier = interview(session, project, created_at=base - datetime.timedelta(hours=2))
    interview(session, project, type=InterviewType.MANUAL_TEST)
    interview(session, project, type=InterviewType.SYNTHETIC_TEST)
    raw = env["key"]()

    body = env["client"].get("/api/v1/interviews", headers=bearer(raw)).json()

    assert body["total"] == 2
    assert [item["interview_id"] for item in body["items"]] == [
        str(earlier),
        str(later),
    ]

    tests = env["client"].get(
        "/api/v1/interviews", params={"type": "manual_test"}, headers=bearer(raw)
    )
    assert tests.json()["total"] == 1


def test_filters_narrow_the_list(env):
    session = env["session"]
    done = interview(session, env["project"], status=InterviewStatus.COMPLETED)
    interview(session, env["project"], status=InterviewStatus.INACTIVE)
    interview(session, env["sibling"], status=InterviewStatus.COMPLETED)
    raw = env["key"]()

    body = (
        env["client"]
        .get(
            "/api/v1/interviews",
            params={"project_id": str(env["project"].id), "status": "completed"},
            headers=bearer(raw),
        )
        .json()
    )

    assert [item["interview_id"] for item in body["items"]] == [str(done)]


def test_updated_since_returns_what_changed_at_or_after_it(env):
    session, project = env["session"], env["project"]
    base = now()
    old = interview(session, project, created_at=base - datetime.timedelta(days=2))
    changed = interview(
        session,
        project,
        created_at=base - datetime.timedelta(days=2),
        last_updated=base - datetime.timedelta(minutes=5),
    )
    new = interview(session, project, created_at=base - datetime.timedelta(minutes=1))
    raw = env["key"]()
    # In UTC, as a partner would send it, against times stored in app time.
    since = (base - datetime.timedelta(minutes=10)).astimezone(datetime.UTC)

    body = (
        env["client"]
        .get(
            "/api/v1/interviews",
            params={"updated_since": since.isoformat()},
            headers=bearer(raw),
        )
        .json()
    )

    ids = [item["interview_id"] for item in body["items"]]
    assert ids == [str(changed), str(new)]
    assert str(old) not in ids


def test_paging_walks_the_whole_list(env):
    session, project = env["session"], env["project"]
    base = now()
    ids = [
        interview(
            session, project, created_at=base - datetime.timedelta(minutes=10 - n)
        )
        for n in range(5)
    ]
    raw = env["key"]()
    seen = []
    for offset in range(0, 5, 2):
        page = env["client"].get(
            "/api/v1/interviews",
            params={"limit": 2, "offset": offset},
            headers=bearer(raw),
        )
        seen += [item["interview_id"] for item in page.json()["items"]]
    assert seen == [str(i) for i in ids]


def test_an_interview_is_served_as_a_webhook_describes_it(env):
    session = env["session"]
    interview_id = interview(
        session,
        env["project"],
        status=InterviewStatus.COMPLETED,
        end_reason=InterviewEndReason.SECURITY,
        external_params={"pid": "R-1"},
    )
    raw = env["key"]()

    body = (
        env["client"]
        .get(f"/api/v1/interviews/{interview_id}", headers=bearer(raw))
        .json()
    )

    assert body["end_reason"] == "security"
    assert body["external_params"] == {"pid": "R-1"}
    assert body["folder_id"] == str(env["folder"].id)
    assert body["created_at"].endswith("Z") or body["created_at"].endswith("+00:00")


# ── Transcript ─────────────────────────────────────────────────────────────


def test_the_transcript_names_questions_by_id_and_describes_answers(env):
    session, project = env["session"], env["project"]
    interview_id = interview(session, project)
    section_id = SECTION.id
    survey_buy = SECTION.questions[1].survey_item
    survey_rank = SECTION.questions[2].survey_item
    rows = [
        (MessageRole.SYSTEM, "internal note", None, None),
        (MessageRole.ASSISTANT, "<b>How</b> do you shop?", SHOP, None),
        (MessageRole.USER, "Online <b>mostly</b>", SHOP, None),
        (MessageRole.ASSISTANT, "<|endofprobe|>", SHOP, None),
        (MessageRole.ASSISTANT, "What do you buy?", BUY, survey_buy),
        (MessageRole.USER, "Bread, Milk, whole, Cheese", BUY, None),
        (MessageRole.ASSISTANT, "Rank these", RANK, survey_rank),
        (MessageRole.USER, '["Quality", "Price"]', RANK, None),
    ]
    for n, (role, content, question_id, item) in enumerate(rows):
        session.add(
            MessageTable(
                message_id=n,
                content=content,
                role=role,
                interview_id=interview_id,
                project_id=project.id,
                section_id=section_id if question_id else None,
                question_id=question_id,
                survey_item=item,
            )
        )
    session.commit()
    raw = env["key"]([ApiScope.TRANSCRIPTS_READ])

    response = env["client"].get(
        f"/api/v1/interviews/{interview_id}/transcript", headers=bearer(raw)
    )

    assert response.status_code == 200
    turns = response.json()["turns"]
    assert "internal note" not in response.text
    assert "endofprobe" not in response.text
    assert [t["role"] for t in turns] == [
        "interviewer",
        "respondent",
        "interviewer",
        "respondent",
        "interviewer",
        "respondent",
    ]
    assert turns[0]["content"] == "How do you shop?"
    # A respondent's markup is what they typed.
    assert turns[1]["content"] == "Online <b>mostly</b>"
    for turn in turns:
        assert turn["section_id"] == str(section_id)
        # Ids, never positions.
        assert not {"section", "main_question", "sub_question"} & set(turn)
    assert turns[1]["question"] == "How do you shop?"
    assert turns[3]["question_id"] == str(BUY)
    assert turns[3]["survey"] == {
        "item_type": "checkbox",
        "options": ["Bread", "Milk, whole", "Eggs"],
        "chosen": ["Bread", "Milk, whole", "Cheese"],
    }
    assert turns[5]["survey"]["chosen"] == ["Quality", "Price"]
    assert turns[5]["content"] != '["Quality", "Price"]'


def test_a_declined_answer_is_marked_skipped(env):
    session, project = env["session"], env["project"]
    interview_id = interview(session, project)
    for n, (role, content) in enumerate(
        [
            (MessageRole.ASSISTANT, "How do you shop?"),
            (MessageRole.USER, "<|noanswer|>"),
        ]
    ):
        session.add(
            MessageTable(
                message_id=n,
                content=content,
                role=role,
                interview_id=interview_id,
                project_id=project.id,
                question_id=SHOP,
            )
        )
    session.commit()
    raw = env["key"]()

    turns = (
        env["client"]
        .get(f"/api/v1/interviews/{interview_id}/transcript", headers=bearer(raw))
        .json()["turns"]
    )

    assert turns[1] | {"created_at": None} == {
        "role": "respondent",
        "content": "",
        "created_at": None,
        "section_id": None,
        "question_id": str(SHOP),
        "question": "How do you shop?",
        "skipped": True,
        "survey": None,
    }


# ── Schema ─────────────────────────────────────────────────────────────────


def test_the_partner_openapi_document_changes_only_deliberately():
    """The partner API is a contract. If this fails, the change reaches
    partners: make sure it only adds, then update the snapshot with
    `UPDATE_SNAPSHOTS=1 uv run pytest tests/test_partner_api.py`."""
    document = TestClient(app).get("/api/v1/openapi.json").json()
    if os.environ.get("UPDATE_SNAPSHOTS"):
        SNAPSHOT.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    assert document == json.loads(SNAPSHOT.read_text())


def test_partner_error_codes_are_error_codes():
    assert set(get_args(PartnerErrorCode)) <= {code.value for code in ErrorCode}


def test_the_dashboard_schema_has_no_partner_routes():
    document = TestClient(app).get("/api/openapi.json").json()
    assert not [path for path in document["paths"] if path.startswith("/api/v1")]
    assert "PartnerInterviewPublic" not in document["components"]["schemas"]
