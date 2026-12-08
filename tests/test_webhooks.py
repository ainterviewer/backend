"""Which status writes enqueue webhook deliveries, and what they carry.

The library writes `ACTIVE` on every connect and `INACTIVE` on every exit of
an unfinished interview, so a reload is `INACTIVE` then `ACTIVE` again. Only
the first `ACTIVE` is a start, and `INACTIVE` reports nothing.
"""

import json

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.types import (
    InterviewEndReason,
    InterviewStatus,
    MessageRole,
    MessageType,
)
from app.db.crud import InterviewDataBase
from app.db.repositories.webhook import WebhookRepository
from app.db.sqlite import register_sqlite
from app.db.tables import (
    InterviewTable,
    MessageTable,
    ProjectFolderTable,
    ProjectTable,
    UserTable,
    WebhookDeliveryTable,
)
from app.types import DeliveryStatus, InterviewType, WebhookEvent
from tests.helpers import create_schema

ALL_EVENTS = list(WebhookEvent)
SECRET_ANSWER = "my GP prescribed me something I would rather not say"


@pytest.fixture
def setup():
    engine = create_engine("sqlite://")
    register_sqlite(engine)
    create_schema(engine)
    with Session(engine) as session:
        user = UserTable(email="a@example.com", password="x", first_name="A")
        folder = ProjectFolderTable(title="f")
        other_folder = ProjectFolderTable(title="g")
        project = ProjectTable(title="p", folder=folder, owner=user)
        sibling = ProjectTable(title="q", folder=folder, owner=user)
        elsewhere = ProjectTable(title="r", folder=other_folder, owner=user)
        session.add_all([user, folder, other_folder, project, sibling, elsewhere])
        session.commit()
        yield {
            "db": InterviewDataBase(session),
            "session": session,
            "folder": folder,
            "other_folder": other_folder,
            "project": project,
            "sibling": sibling,
            "elsewhere": elsewhere,
        }


def make_interview(session, project, type=InterviewType.DISTRIBUTED, **kwargs):
    row = InterviewTable(
        project=project, interview_guide=InterviewGuide(), type=type, **kwargs
    )
    session.add(row)
    session.commit()
    return row.id


def deliveries(session, interview_id=None):
    statement = select(WebhookDeliveryTable).order_by(WebhookDeliveryTable.created_at)
    if interview_id is not None:
        statement = statement.where(WebhookDeliveryTable.interview_id == interview_id)
    return list(session.scalars(statement))


def write(db, project, interview_id, status, **kwargs):
    db.update_interview_status(project.id, interview_id, status=status, **kwargs)


# ── Transitions ────────────────────────────────────────────────────────────


def test_the_first_connect_is_a_start(setup):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project)

    write(db, project, interview_id, InterviewStatus.ACTIVE)

    [delivery] = deliveries(session)
    assert delivery.event == WebhookEvent.INTERVIEW_STARTED
    assert delivery.status == DeliveryStatus.PENDING
    assert session.get(InterviewTable, interview_id).started_at is not None


def test_reconnects_and_resumes_are_not_starts(setup):
    """The most important test here: without it every page reload reports a
    new start to every partner."""
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project)

    write(db, project, interview_id, InterviewStatus.ACTIVE)
    started_at = session.get(InterviewTable, interview_id).started_at
    for _ in range(3):
        write(db, project, interview_id, InterviewStatus.INACTIVE, time_spent=5)
        write(db, project, interview_id, InterviewStatus.ACTIVE)

    assert [d.event for d in deliveries(session)] == [WebhookEvent.INTERVIEW_STARTED]
    session.expire_all()
    assert session.get(InterviewTable, interview_id).started_at == started_at


def test_completing_is_reported_once_with_how_it_ended(setup):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project)

    write(db, project, interview_id, InterviewStatus.ACTIVE)
    write(
        db,
        project,
        interview_id,
        InterviewStatus.COMPLETED,
        end_reason=InterviewEndReason.CONDITION,
    )
    write(
        db,
        project,
        interview_id,
        InterviewStatus.COMPLETED,
        end_reason=InterviewEndReason.CONDITION,
    )

    events = [d.event for d in deliveries(session)]
    assert events == [WebhookEvent.INTERVIEW_STARTED, WebhookEvent.INTERVIEW_COMPLETED]
    completed = deliveries(session)[-1].payload["data"]
    assert completed["status"] == "completed"
    assert completed["end_reason"] == "condition"


def test_a_security_ending_is_reported_as_such(setup):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project, started_at=None)

    write(
        db,
        project,
        interview_id,
        InterviewStatus.COMPLETED,
        end_reason=InterviewEndReason.SECURITY,
    )

    [delivery] = deliveries(session)
    assert delivery.payload["data"]["end_reason"] == "security"


def test_time_only_writes_and_leaving_report_nothing(setup):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project)

    db.update_interview_status(project.id, interview_id, time_spent=10)
    write(db, project, interview_id, InterviewStatus.INACTIVE, time_spent=10)

    assert deliveries(session) == []


def test_the_startup_sweep_reports_nothing(setup):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project)
    write(db, project, interview_id, InterviewStatus.ACTIVE)
    session.execute(delete(WebhookDeliveryTable))
    session.commit()

    db.on_startup()

    session.expire_all()
    assert session.get(InterviewTable, interview_id).status == InterviewStatus.INACTIVE
    assert deliveries(session) == []


# ── Which endpoints are told ───────────────────────────────────────────────


def test_without_endpoints_nothing_is_written(setup):
    db, session, project = setup["db"], setup["session"], setup["project"]
    interview_id = make_interview(session, project)

    write(db, project, interview_id, InterviewStatus.ACTIVE)

    assert deliveries(session) == []
    assert session.get(InterviewTable, interview_id).started_at is not None


@pytest.mark.parametrize(
    ("interview_type", "include_tests", "expected"),
    [
        (InterviewType.DISTRIBUTED, False, 1),
        (InterviewType.MANUAL_TEST, False, 0),
        (InterviewType.MANUAL_TEST, True, 1),
        (InterviewType.SYNTHETIC_TEST, False, 0),
        (InterviewType.SYNTHETIC_TEST, True, 0),
    ],
)
def test_tests_are_sent_only_when_asked_for_and_simulations_never(
    setup, interview_type, include_tests, expected
):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(
        setup["folder"].id,
        "https://p.example",
        ALL_EVENTS,
        include_tests=include_tests,
    )
    interview_id = make_interview(session, project, type=interview_type)

    write(db, project, interview_id, InterviewStatus.ACTIVE)

    assert len(deliveries(session)) == expected


def test_endpoints_are_matched_by_folder_project_event_and_enabled(setup):
    db, session = setup["db"], setup["session"]
    project, sibling = setup["project"], setup["sibling"]
    folder = setup["folder"]
    hooks = db.webhooks
    wants_all = hooks.create_endpoint(folder.id, "https://all.example", ALL_EVENTS)
    only_sibling = hooks.create_endpoint(
        folder.id, "https://sib.example", ALL_EVENTS, project_ids=[sibling.id]
    )
    only_completed = hooks.create_endpoint(
        folder.id, "https://done.example", [WebhookEvent.INTERVIEW_COMPLETED]
    )
    other_folder = hooks.create_endpoint(
        setup["other_folder"].id, "https://other.example", ALL_EVENTS
    )
    disabled = hooks.create_endpoint(folder.id, "https://off.example", ALL_EVENTS)
    disabled.enabled = False
    session.commit()

    interview_id = make_interview(session, project)
    write(db, project, interview_id, InterviewStatus.ACTIVE)
    sibling_interview = make_interview(session, sibling)
    write(db, sibling, sibling_interview, InterviewStatus.ACTIVE)

    told = {(d.endpoint_id, d.interview_id) for d in deliveries(session)}
    assert told == {
        (wants_all.id, interview_id),
        (wants_all.id, sibling_interview),
        (only_sibling.id, sibling_interview),
    }
    assert only_completed.id not in {e for e, _ in told}
    assert other_folder.id not in {e for e, _ in told}
    assert disabled.id not in {e for e, _ in told}


# ── Failure isolation ──────────────────────────────────────────────────────


def test_a_failing_enqueue_does_not_stop_the_status_write(setup, monkeypatch):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project)

    def broken(self, interview_id):
        raise RuntimeError("payload bug")

    monkeypatch.setattr(WebhookRepository, "interview_data", broken)
    write(db, project, interview_id, InterviewStatus.ACTIVE)

    session.expire_all()
    assert session.get(InterviewTable, interview_id).status == InterviewStatus.ACTIVE
    assert deliveries(session) == []


def test_a_rolled_back_status_write_leaves_no_delivery(setup, monkeypatch):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project)

    def failing_commit():
        raise RuntimeError("disk full")

    monkeypatch.setattr(session, "commit", failing_commit)
    with pytest.raises(RuntimeError):
        write(db, project, interview_id, InterviewStatus.ACTIVE)
    session.rollback()
    monkeypatch.undo()

    assert deliveries(session) == []
    assert session.get(InterviewTable, interview_id).status == InterviewStatus.INACTIVE


def test_deleting_an_interview_deletes_its_deliveries(setup):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project)
    write(db, project, interview_id, InterviewStatus.ACTIVE)
    assert deliveries(session)

    db.interviews.delete_interviews(project.id, [interview_id])

    assert deliveries(session) == []


# ── The payload ────────────────────────────────────────────────────────────


def test_the_payload_identifies_the_interview_and_its_respondent(setup):
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(
        session, project, external_params={"respondent_id": "abc-123"}, language="DA"
    )

    write(db, project, interview_id, InterviewStatus.ACTIVE)

    [delivery] = deliveries(session)
    payload = delivery.payload
    assert payload["id"] == str(delivery.id)
    assert payload["event"] == "interview.started"
    data = payload["data"]
    assert data["interview_id"] == str(interview_id)
    assert data["project_id"] == str(project.id)
    assert data["folder_id"] == str(setup["folder"].id)
    assert data["type"] == "distributed"
    assert data["status"] == "active"
    assert data["language"] == "DA"
    assert data["external_params"] == {"respondent_id": "abc-123"}
    assert data["started_at"] is not None
    assert data["started_at"].endswith("Z")
    assert data["content_version"] is None
    assert payload["links"]["transcript"].endswith(
        f"/api/v1/interviews/{interview_id}/transcript"
    )


def test_the_payload_carries_nothing_the_respondent_said(setup):
    """Asserted on the serialised body and on a fixed key set, so a field
    added to the interview can never carry transcript text into a webhook
    unnoticed."""
    db, session, project = setup["db"], setup["session"], setup["project"]
    db.webhooks.create_endpoint(setup["folder"].id, "https://p.example", ALL_EVENTS)
    interview_id = make_interview(session, project)
    write(db, project, interview_id, InterviewStatus.ACTIVE)
    session.add(
        MessageTable(
            message_id=1,
            content=SECRET_ANSWER,
            role=MessageRole.USER,
            interview_id=interview_id,
            project_id=project.id,
            message_type=MessageType.TEXT,
        )
    )
    session.commit()

    write(
        db,
        project,
        interview_id,
        InterviewStatus.COMPLETED,
        end_reason=InterviewEndReason.FINISHED,
    )

    completed = deliveries(session)[-1]
    assert SECRET_ANSWER not in json.dumps(completed.payload)
    assert set(completed.payload) == {"id", "event", "created_at", "data", "links"}
    assert set(completed.payload["data"]) == {
        "interview_id",
        "project_id",
        "folder_id",
        "type",
        "status",
        "end_reason",
        "language",
        "content_version",
        "created_at",
        "started_at",
        "last_updated",
        "total_time_spent",
        "n_messages",
        "participant_id",
        "external_params",
    }
    assert completed.payload["data"]["n_messages"] == 1
