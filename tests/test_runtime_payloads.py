"""Content frozen for the runtime version it runs on (`app/runtime/payloads.py`).

What the editor shows is what runs: a field the runtime version knows is always
written out, one it does not know is dropped while unused and refused by name
when used. Publishing and testing freeze the content and have the runtime
version's worker -- the library's worker app, in process -- confirm it; the
interview's own guide is made by that worker from the frozen copy.
"""

import copy
import uuid

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from ainterviewer.agents.config import AgentConfigs
from ainterviewer.compat import SCHEMA_VERSION, Kind
from ainterviewer.interview_guides import (
    InterviewGuide,
    LocalizedInterviewGuide,
    RadioItem,
)
from ainterviewer.interview_guides.conditions import Condition
from ainterviewer.worker.server import RUNTIME_VERSION
from app.db.crud import InterviewDataBase
from app.db.repositories.runtime import RuntimeRepository
from app.db.tables import (
    Base,
    InterviewTable,
    ProjectContentVersionTable,
    ProjectFolderTable,
    RuntimeVersionTable,
    UserTable,
)
from app.runtime import workers
from app.runtime.payloads import (
    RuntimeUnavailable,
    StartPointRefused,
    UnsupportedContent,
    as_interview_guide,
    prepare_guide,
    serialise,
)
from app.runtime.workers import Problem, Worker
from app.types import ContentVersionKind, InterviewType, RuntimeVersionStatus

ITEMS = [
    {"type": "radio", "options": ["a", "b"], "shuffle_options": True},
    {"type": "checkbox", "options": ["a", "b"]},
    {"type": "likert", "options": ["no", "yes"]},
    {"type": "likert_grid", "options": ["no", "yes"], "rows": [{"text": "r"}]},
    {"type": "slider", "min": 0, "max": 10},
    {"type": "number"},
    {"type": "date"},
    {"type": "time"},
    {"type": "datetime"},
    {"type": "list", "max_entries": 3},
    {"type": "ranking", "options": ["a", "b", "c"]},
]


def _guide() -> InterviewGuide:
    return InterviewGuide.model_validate(
        {
            "introduction": "Hello",
            "question_sections": [
                {
                    "description": "Section",
                    "questions": [
                        {"main_question": "Free?", "max_probes_n": 5},
                        *(
                            {"main_question": f"Item {n}?", "survey_item": item}
                            for n, item in enumerate(ITEMS)
                        ),
                    ],
                }
            ],
        }
    )


def _schema(kind: str = "interview_guide") -> dict:
    with Worker(RUNTIME_VERSION) as worker:
        return copy.deepcopy(worker.schema()[kind])


def _without(schema: dict, model: str, field: str) -> dict:
    """`schema` as a runtime version that lacks `model.field` has it."""
    del schema["$defs"][model]["properties"][field]
    return schema


# ── Serialising ──────────────────────────────────────────────────────────────


def test_serialising_for_the_backends_own_version_changes_nothing():
    guide = _guide()
    radio = guide.question_sections[0].questions[1]
    radio.conditions = [
        Condition.model_validate(
            {
                "action": "end_interview",
                "ending": "message",
                "end_message": "Sorry, that is all.",
                "blocks": [
                    {
                        "question_context": {
                            "question_id": radio.id,
                            "question_index": (0, 1),
                        },
                        "evaluation": [{"trigger_value": "b"}],
                    }
                ],
            }
        )
    ]

    frozen = serialise(guide, Kind.INTERVIEW_GUIDE, _schema(), SCHEMA_VERSION)

    assert frozen == guide.model_dump(mode="json")
    assert InterviewGuide.model_validate(frozen) == guide


def test_agent_configs_serialise_unchanged_too():
    configs = AgentConfigs()
    configs.probing.temperature = 0.3

    frozen = serialise(
        configs, Kind.AGENT_CONFIGS, _schema("agent_configs"), SCHEMA_VERSION
    )

    assert frozen == configs.model_dump(mode="json")


def test_an_unknown_field_at_its_default_is_left_out():
    older = _without(_schema(), "Question", "can_skip")
    guide = _guide()

    frozen = serialise(guide, Kind.INTERVIEW_GUIDE, older, SCHEMA_VERSION)

    questions = frozen["question_sections"][0]["questions"]
    assert all("can_skip" not in question for question in questions)
    # Everything the version knows is written out, its defaults included.
    assert questions[0]["max_probes_n"] == 5
    assert "check_if_answered" in questions[0]


def test_an_unknown_field_in_use_is_kept_for_the_worker_to_refuse():
    older = _without(_schema(), "Question", "can_skip")
    guide = _guide()
    guide.question_sections[0].questions[1].can_skip = False

    frozen = serialise(guide, Kind.INTERVIEW_GUIDE, older, SCHEMA_VERSION)

    questions = frozen["question_sections"][0]["questions"]
    assert questions[1]["can_skip"] is False
    assert "can_skip" not in questions[0]


def test_survey_items_are_fitted_by_their_type():
    older = _without(_schema(), "RadioItem", "shuffle_options")
    guide = _guide()

    frozen = serialise(guide, Kind.INTERVIEW_GUIDE, older, SCHEMA_VERSION)

    radio = frozen["question_sections"][0]["questions"][1]["survey_item"]
    # In use, so kept; the checkbox's own `shuffle_options` is untouched.
    assert radio["shuffle_options"] is True
    checkbox = frozen["question_sections"][0]["questions"][2]["survey_item"]
    assert "shuffle_options" in checkbox


# ── Publishing and testing ───────────────────────────────────────────────────


@pytest.fixture
def db():
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _enforce(dbapi_connection, _):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        user = UserTable(email="a@example.com", password="x", first_name="Ada")
        folder = ProjectFolderTable(title="f")
        session.add_all([user, folder])
        session.commit()
        database = InterviewDataBase(session)
        project_id = database.projects.create_project(
            folder_id=folder.id, title="p", owner_id=user.id, default_language="EN"
        )
        database.projects.update_guide(
            project_id, LocalizedInterviewGuide.from_rendered({"EN": _guide()}, "EN")
        )
        yield database, project_id, user.id


def _version(database, version_id) -> ProjectContentVersionTable:
    return database.session.get(ProjectContentVersionTable, version_id)


def test_a_publish_is_frozen_for_the_default_runtime_version(db):
    database, project_id, user_id = db

    published = database.versions.publish(project_id, user_id, None)

    version = _version(database, published.id)
    assert version.runtime_version == RUNTIME_VERSION
    payload = version.runtime_payload
    assert payload is not None
    assert payload["schema_version"] == SCHEMA_VERSION
    rendered = database.projects.get_project_localization(
        project_id, "EN", source=published.id
    ).interview_guide
    assert InterviewGuide.model_validate(payload["guides"]["EN"]) == rendered
    assert payload["agent_configs"] == AgentConfigs().model_dump(mode="json")


def test_a_publish_the_runtime_version_refuses_names_what_it_lacks(db, monkeypatch):
    database, project_id, user_id = db
    problem = Problem(path="guide.question_sections.0.questions.1.foo", message="x")
    monkeypatch.setattr(
        Worker,
        "validate",
        lambda self, payload: [problem] if "guide" in payload else [],
    )

    with pytest.raises(UnsupportedContent) as refused:
        database.versions.publish(project_id, user_id, None)

    assert refused.value.runtime_version == RUNTIME_VERSION
    assert refused.value.unsupported == [problem.path]
    assert refused.value.body()["unsupported"] == [problem.path]
    assert not database.versions.is_published(project_id)


def test_nothing_is_published_while_the_worker_is_down(db, monkeypatch):
    database, project_id, user_id = db
    monkeypatch.setattr(
        workers,
        "http_client",
        lambda version: workers.httpx.Client(base_url="http://127.0.0.1:1"),
    )

    with pytest.raises(RuntimeUnavailable):
        database.versions.publish(project_id, user_id, None)
    assert not database.versions.is_published(project_id)


def test_a_test_reuses_a_snapshot_only_for_the_same_runtime_version(db):
    database, project_id, _ = db

    first = database.versions.snapshot(project_id, ContentVersionKind.TEST)
    again = database.versions.snapshot(project_id, ContentVersionKind.TEST)
    assert again.id == first.id

    # The draft now publishes to another runtime version.
    database.session.add(
        RuntimeVersionTable(
            version="0.99", status=RuntimeVersionStatus.SUPPORTED, is_default=True
        )
    )
    database.session.flush()
    with pytest.raises(RuntimeUnavailable):
        # No worker answers as 0.99: the one in process reports its own.
        database.versions.snapshot(project_id, ContentVersionKind.TEST)


def test_an_unfrozen_snapshot_is_frozen_when_a_test_reuses_it(db):
    database, project_id, _ = db
    auto = database.versions.snapshot(project_id, ContentVersionKind.AUTO)
    assert auto.runtime_version is None

    test = database.versions.snapshot(project_id, ContentVersionKind.TEST)

    assert test.id == auto.id
    assert test.runtime_version == RUNTIME_VERSION
    assert test.runtime_payload is not None


# ── Which runtime version ────────────────────────────────────────────────────


def _interview(database, project_id, interview_type):
    database.session.add(
        InterviewTable(
            project_id=project_id,
            interview_guide=_guide(),
            type=interview_type,
        )
    )
    database.session.commit()


def test_the_runtime_version_sticks_from_the_first_real_interview(db):
    database, project_id, user_id = db
    runtimes = RuntimeRepository(database.session)
    # Published on the runtime version of the worker in process, which a
    # newer default has since replaced.
    database.versions.publish(project_id, user_id, None)
    database.session.add_all(
        [
            RuntimeVersionTable(
                version=RUNTIME_VERSION, status=RuntimeVersionStatus.SUPPORTED
            ),
            RuntimeVersionTable(
                version="0.99", status=RuntimeVersionStatus.SUPPORTED, is_default=True
            ),
        ]
    )
    database.session.commit()

    # Tests do not count: the draft still publishes to the default.
    _interview(database, project_id, InterviewType.MANUAL_TEST)
    assert runtimes.target_version(project_id) == "0.99"

    # From the first respondent on, it stays on the published one...
    _interview(database, project_id, InterviewType.DISTRIBUTED)
    assert runtimes.target_version(project_id) == RUNTIME_VERSION

    # ...until that retires.
    current = database.session.execute(
        select(RuntimeVersionTable).where(
            RuntimeVersionTable.version == RUNTIME_VERSION
        )
    ).scalar_one()
    current.status = RuntimeVersionStatus.RETIRED
    database.session.commit()
    assert runtimes.target_version(project_id) == "0.99"


# ── Preparing an interview's guide ───────────────────────────────────────────


def _payload(database, project_id) -> tuple[str, dict]:
    snapshot = database.versions.snapshot(project_id, ContentVersionKind.TEST)
    return database.versions.frozen(project_id, snapshot.id)


def test_the_interview_guide_is_the_prepared_guide_read_back(db):
    database, project_id, _ = db
    runtime_version, payload = _payload(database, project_id)

    prepared = prepare_guide(runtime_version, payload, "EN")

    assert prepared.runtime_version == RUNTIME_VERSION
    assert prepared.interview_guide == as_interview_guide(
        prepared.runtime_guide, SCHEMA_VERSION
    )
    # What the worker drew for this interview is in both copies.
    radio = prepared.interview_guide.question_sections[0].questions[1].survey_item
    assert isinstance(radio, RadioItem)
    assert radio.option_order is not None
    assert prepared.start_question_id is None


def test_a_test_starts_where_the_worker_cuts_the_guide(db):
    database, project_id, _ = db
    runtime_version, payload = _payload(database, project_id)
    start = _guide().question_sections[0].questions[3]
    start_id = uuid.UUID(
        payload["guides"]["EN"]["question_sections"][0]["questions"][3]["id"]
    )

    prepared = prepare_guide(runtime_version, payload, "EN", start_question_id=start_id)

    questions = prepared.interview_guide.question_sections[0].questions
    assert questions[0].id == start_id
    assert questions[0].main_question == start.main_question
    assert prepared.interview_guide.introduction == ""
    assert prepared.start_question_id == start_id


def test_a_start_point_off_the_guide_is_refused(db):
    database, project_id, _ = db
    runtime_version, payload = _payload(database, project_id)

    with pytest.raises(StartPointRefused):
        prepare_guide(runtime_version, payload, "EN", start_section_id=uuid.uuid4())


def test_fixed_answers_get_one_probe_per_question(db):
    database, project_id, _ = db
    runtime_version, payload = _payload(database, project_id)

    prepared = prepare_guide(runtime_version, payload, "EN", reduce=True)

    free = prepared.interview_guide.question_sections[0].questions[0]
    assert free.max_probes_n == 1
