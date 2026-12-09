"""The versions of a project's content, over HTTP: what respondents are
served, and that concurrent editors cannot overwrite each other.

Driven through the app with the database swapped for an in-memory one, since
what is pinned here is the wiring -- headers, status codes, which content a
public route reads -- more than the repository behind it
(test_content_versions.py).
"""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.auth import AuthToken
from app.db.crud import InterviewDataBase
from app.db.tables import (
    CollaboratorTable,
    InterviewTable,
    ProjectFolderTable,
    UserTable,
)
from app.db.triggers import register_trigger_functions
from app.dependencies import get_db
from app.main import app
from app.types import (
    CollaboratorRole,
    ContentError,
    ContentPart,
    PreviewFeature,
    ProjectStatus,
    Scope,
)
from tests.helpers import ask_first_question, create_schema


@pytest.fixture
def setup():
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _enforce(dbapi_connection, _):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    register_trigger_functions(engine)
    create_schema(engine)

    with Session(engine) as session:
        user = UserTable(email="a@example.com", password="x", first_name="Ada")
        folder = ProjectFolderTable(title="f")
        session.add_all([user, folder])
        session.flush()
        session.add(
            CollaboratorTable(
                folder_id=folder.id, user_id=user.id, role=CollaboratorRole.EDITOR
            )
        )
        session.commit()
        database = InterviewDataBase(session)
        project_id = database.projects.create_project(
            folder_id=folder.id, title="p", owner_id=user.id, default_language="EN"
        )
        ask_first_question(database, project_id)
        user_id = user.id

    def _db():
        with Session(engine) as session:
            yield InterviewDataBase(session)

    app.dependency_overrides[get_db] = _db
    token = AuthToken(user_id=user_id, scope=Scope.USER).encode()
    client = TestClient(app, cookies={"access_token": token})
    yield client, project_id, engine
    app.dependency_overrides.clear()


def _publish(client, project_id):
    status = client.get(f"/api/projects/{project_id}/versions/status")
    return client.post(
        f"/api/projects/{project_id}/versions",
        json={"publish": True},
        headers={"If-Match": status.headers["ETag"]},
    )


def test_a_save_must_be_based_on_the_current_revision(setup):
    client, project_id, _ = setup
    url = f"/api/projects/{project_id}/guide"
    loaded = client.get(url)
    etag = loaded.headers["ETag"]
    edited = {**loaded.json(), "introduction": {"EN": "Hello"}}

    assert client.put(url, json=edited).status_code == 428

    saved = client.put(url, json=edited, headers={"If-Match": etag})
    assert saved.status_code == 200
    assert saved.headers["ETag"] != etag

    # A second editor still holding the first revision.
    stale = client.put(url, json=edited, headers={"If-Match": etag})
    assert stale.status_code == 412
    assert stale.json()["code"] == "stale_revision"
    assert f'"{stale.json()["current_revision"]}"' == saved.headers["ETag"]


def test_saving_one_part_leaves_the_others_editable_but_not_publishable(setup):
    client, project_id, _ = setup
    guide_url = f"/api/projects/{project_id}/guide"
    consent_url = f"/api/projects/{project_id}/consent"
    guide = client.get(guide_url)
    consent_etag = client.get(consent_url).headers["ETag"]
    status = client.get(f"/api/projects/{project_id}/versions/status")

    saved = client.put(
        guide_url,
        json={**guide.json(), "introduction": {"EN": "Hello"}},
        headers={"If-Match": guide.headers["ETag"]},
    )
    assert saved.status_code == 200

    # The consent editor loaded before the guide was saved, and is not stale.
    consent = {"title": {"EN": "Consent"}, "text": {"EN": "Agree?"}}
    assert (
        client.put(
            consent_url,
            json=consent,
            headers={"If-Match": consent_etag},
        ).status_code
        == 200
    )

    # Publishing covers every part, so it is stale after either save.
    publish = client.post(
        f"/api/projects/{project_id}/versions",
        json={"publish": True},
        headers={"If-Match": status.headers["ETag"]},
    )
    assert publish.status_code == 412
    assert publish.json()["part"] is None

    # And a stale part names itself.
    stale = client.put(
        guide_url,
        json=guide.json(),
        headers={"If-Match": guide.headers["ETag"]},
    )
    assert stale.status_code == 412
    assert stale.json()["part"] == "guide"


def test_respondents_get_nothing_until_the_project_is_published(setup):
    client, project_id, _ = setup
    respondent = TestClient(app)
    languages = f"/api/projects/{project_id}/available_languages"

    refused = respondent.get(languages)
    assert refused.status_code == 409
    assert refused.json()["code"] == "not_published"
    consent = respondent.get(f"/api/projects/{project_id}/guide/consent/EN")
    assert consent.status_code == 409

    # The draft is for the project's collaborators only.
    assert respondent.get(languages, params={"draft": True}).status_code == 401
    draft = client.get(languages, params={"draft": True})
    assert [lang["code"] for lang in draft.json()] == ["EN"]

    published = _publish(client, project_id)
    assert published.status_code == 200
    assert published.json()["semver"] == "1.0.0"
    assert respondent.get(languages).status_code == 200


def test_the_history_lists_the_kinds_asked_for(setup):
    client, project_id, _ = setup
    url = f"/api/projects/{project_id}/versions"
    status = client.get(f"{url}/status")
    kept = client.post(
        url, json={"label": "Kept"}, headers={"If-Match": status.headers["ETag"]}
    )
    assert kept.status_code == 200
    assert _publish(client, project_id).status_code == 200

    published = client.get(url, params={"kind": ["publish"]}).json()
    both = client.get(url, params={"kind": ["publish", "manual"]}).json()

    assert [v["kind"] for v in published["items"]] == ["publish"]
    assert published["total"] == 1
    assert both["total"] == client.get(url).json()["total"] == 2


def test_a_guide_with_an_empty_question_is_not_published(setup):
    # A new project's guide starts with one, and holds it until a save.
    client, project_id, engine = setup
    with Session(engine) as session:
        projects = InterviewDataBase(session).projects
        guide = projects.get_guide(project_id)
        guide.question_sections[0].questions[0].main_question["EN"] = " "
        projects.update_guide(project_id, guide)
        session.commit()

    refused = _publish(client, project_id)

    assert refused.status_code == 409
    assert refused.json()["code"] == "cannot_publish"
    assert refused.json()["detail"] == (
        "Question 1.1 has no text. Write the questions, or delete them, "
        "before publishing."
    )


def test_a_guide_saved_without_its_unwritten_questions_is_not_published(setup):
    # The doc saved the draft without them: only publishing waits on them.
    client, project_id, engine = setup
    with Session(engine) as session:
        database = InterviewDataBase(session)
        database.content_docs.save(
            project_id,
            ContentPart.GUIDE,
            b"",
            database.content_docs.column(project_id, ContentPart.GUIDE).revision,
            database.projects.get_guide(project_id),
            [ContentError(message="Question 1.2 has no text.", skipped=True)],
        )
        session.commit()

    refused = _publish(client, project_id)

    assert refused.status_code == 409
    assert refused.json()["detail"] == (
        "Question 1.2 has no text. Write the question, or delete it, before publishing."
    )


def test_a_welcome_saved_without_its_contact_box_is_not_published(setup):
    client, project_id, engine = setup
    with Session(engine) as session:
        database = InterviewDataBase(session)
        database.content_docs.save(
            project_id,
            ContentPart.WELCOME,
            b"",
            database.content_docs.column(project_id, ContentPart.WELCOME).revision,
            None,
            [ContentError(message="Enter a contact email address.", skipped=True)],
        )
        session.commit()

    refused = _publish(client, project_id)

    assert refused.status_code == 409
    assert refused.json()["detail"] == (
        "Enter a contact email address on the welcome page, or stop showing the "
        "contact box, before publishing."
    )


def test_distributed_interviews_run_the_published_version(setup):
    client, project_id, engine = setup
    respondent = TestClient(app)
    create = f"/api/projects/{project_id}/EN/interviews"

    assert respondent.post(create, json={}).status_code == 409

    version_id = _publish(client, project_id).json()["id"]
    assert respondent.post(create, json={}).status_code == 200

    # A test runs the draft: with nothing changed, that is the published one.
    test = client.post(create, json={"interview_type": "manual_test"})
    assert test.status_code == 200

    with Session(engine) as session:
        versions = set(
            session.execute(select(InterviewTable.content_version_id)).scalars()
        )
    assert {str(v) for v in versions} == {version_id}


def test_an_inactive_project_takes_no_new_respondents(setup):
    client, project_id, engine = setup
    respondent = TestClient(app)
    create = f"/api/projects/{project_id}/EN/interviews"
    validate = f"/api/projects/{project_id}/external_params/validate"
    _publish(client, project_id)

    def set_status(status):
        with Session(engine) as session:
            InterviewDataBase(session).projects.change_project_status(
                project_id, status
            )

    set_status(ProjectStatus.INACTIVE)
    for refused in (
        respondent.post(validate, json={}),
        respondent.post(create, json={}),
    ):
        assert refused.status_code == 409
        assert refused.json()["code"] == "not_distributable"

    # Collaborators can still try it out.
    test = client.post(create, json={"interview_type": "manual_test"})
    assert test.status_code == 200

    set_status(ProjectStatus.ACTIVE)
    assert respondent.post(create, json={}).status_code == 200


def test_participants_are_not_emailed_links_that_would_not_open(setup):
    client, project_id, engine = setup
    with Session(engine) as session:
        user_id = session.scalars(select(UserTable.id)).one()
    token = AuthToken(
        user_id=user_id,
        scope=Scope.USER,
        preview_features=[PreviewFeature.PARTICIPANTS],
    ).encode()
    editor = TestClient(app, cookies={"access_token": token})
    sends = [
        f"/api/projects/{project_id}/participants/send-email",
        f"/api/projects/{project_id}/participants/send-reminder-email",
    ]

    for send in sends:
        refused = editor.post(send, json={"participant_ids": None})
        assert refused.status_code == 409
        assert refused.json()["code"] == "not_published"

    _publish(client, project_id)
    with Session(engine) as session:
        InterviewDataBase(session).projects.change_project_status(
            project_id, ProjectStatus.INACTIVE
        )
    for send in sends:
        refused = editor.post(send, json={"participant_ids": None})
        assert refused.status_code == 409
        assert refused.json()["code"] == "not_distributable"
        assert "inactive" in refused.json()["detail"]


def test_publishing_reports_what_blocks_it(setup):
    client, project_id, _ = setup
    client.post(
        f"/api/projects/{project_id}/available_languages",
        json={"language": "DA", "translate": False},
    )
    # Ready: a language still in progress would not hold publishing back.
    client.put(
        f"/api/projects/{project_id}/available_languages/DA/in_progress",
        json={"in_progress": False},
    )
    url = f"/api/projects/{project_id}/guide"
    loaded = client.get(url)
    guide = loaded.json()
    guide["introduction"] = {"EN": "Hello"}
    client.put(url, json=guide, headers={"If-Match": loaded.headers["ETag"]})

    refused = _publish(client, project_id)

    assert refused.status_code == 409
    assert refused.json()["code"] == "cannot_publish"
    assert "guide.introduction" in refused.json()["missing"]["DA"]


def test_a_question_for_an_unsaved_section_is_told_apart(setup):
    # The editor asks for a question in a section added since the last save,
    # which the server does not have yet, and says so rather than "failed".
    client, project_id, _ = setup
    response = client.post(
        f"/api/projects/{project_id}/EN/guide/section/question/generate",
        json={"prompt": "ask about bikes", "section_id": str(uuid4())},
    )
    assert response.status_code == 404
    assert response.json()["code"] == "section_not_found"


# A test started part-way through the guide (app/services/guide_start.py).


def _draft_question_id(engine, project_id):
    with Session(engine) as session:
        guide = (
            InterviewDataBase(session)
            .projects.get_project_localization(
                project_id, "EN", source="draft", or_default=True
            )
            .interview_guide
        )
    return str(guide.question_sections[0].questions[0].id)


def test_a_manual_test_can_start_at_a_question(setup):
    client, project_id, engine = setup
    question_id = _draft_question_id(engine, project_id)

    created = client.post(
        f"/api/projects/{project_id}/EN/interviews",
        json={"interview_type": "manual_test", "start_question_id": question_id},
    )
    assert created.status_code == 200

    with Session(engine) as session:
        interview = session.execute(select(InterviewTable)).scalar_one()
        assert str(interview.start_question_id) == question_id
        assert interview.interview_guide.introduction == ""

    listed = client.get(
        f"/api/projects/{project_id}/interviews",
        params={"interview_types": ["manual_test"]},
    )
    assert listed.status_code == 200
    (row,) = listed.json()["items"]
    assert row["start_question_id"] == question_id


def test_only_a_manual_test_starts_part_way(setup):
    client, project_id, engine = setup
    question_id = _draft_question_id(engine, project_id)
    create = f"/api/projects/{project_id}/EN/interviews"

    for interview_type in ("distributed", "synthetic_test"):
        refused = client.post(
            create,
            json={"interview_type": interview_type, "start_question_id": question_id},
        )
        assert refused.status_code == 422

    unknown = client.post(
        create,
        json={"interview_type": "manual_test", "start_question_id": str(uuid4())},
    )
    assert unknown.status_code == 422

    with Session(engine) as session:
        assert session.execute(select(InterviewTable)).first() is None


def test_the_draft_is_served_in_a_versions_shape_to_compare_against(setup):
    client, project_id, _ = setup
    guide_url = f"/api/projects/{project_id}/guide"
    guide = client.get(guide_url)
    client.put(
        guide_url,
        json={**guide.json(), "introduction": {"EN": "Hello"}},
        headers={"If-Match": guide.headers["ETag"]},
    )
    _publish(client, project_id)
    guide = client.get(guide_url)
    client.put(
        guide_url,
        json={**guide.json(), "introduction": {"EN": "Hi"}},
        headers={"If-Match": guide.headers["ETag"]},
    )

    draft = client.get(f"/api/projects/{project_id}/versions/draft")
    assert draft.status_code == 200
    status = client.get(f"/api/projects/{project_id}/versions/status")
    assert draft.headers["ETag"] == status.headers["ETag"]
    assert draft.json()["guide"]["introduction"] == {"EN": "Hi"}

    published_id = status.json()["published"]["id"]
    published = client.get(f"/api/projects/{project_id}/versions/{published_id}").json()
    assert published["guide"]["introduction"] == {"EN": "Hello"}
    # The content fields line up, so the two can be compared field by field.
    content = set(draft.json()) - {"revision"}
    assert content <= set(published)


def test_a_project_is_copied_from_its_draft_or_one_of_its_versions(setup):
    client, project_id, _ = setup
    launch = _publish(client, project_id).json()
    url = f"/api/projects/{project_id}/clone"

    from_draft = client.post(url)
    from_launch = client.post(
        url, json={"version_id": launch["id"], "title": "  Pilot  "}
    )
    duplicate = client.post(url, json={"title": "Pilot"})
    blank = client.post(url, json={"title": "  "})
    unknown = client.post(url, json={"version_id": str(uuid4())})

    assert from_draft.status_code == 200
    assert from_draft.json()["cloned_from_project_id"] == str(project_id)
    assert from_draft.json()["cloned_from_version_id"] is None
    assert from_draft.json()["title"] == "p (Copy)"
    assert from_launch.json()["title"] == "Pilot"
    assert duplicate.status_code == 409
    assert blank.status_code == 422
    assert from_launch.json()["cloned_from_version_id"] == launch["id"]
    assert unknown.status_code == 404
    history = client.get(f"/api/projects/{from_launch.json()['id']}/versions").json()
    assert [v["label"] for v in history["items"]] == ["Copied from p, v1.0.0"]
