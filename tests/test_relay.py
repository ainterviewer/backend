"""`/ws/ai` relays an interview to its runtime version's worker.

Against the real worker app of the library the backend pins, served on a local
port, so the relay is exercised over real websockets end to end: the client
frames it sends, the rows it stores, and the status it keeps. The guides need
no language model.
"""

import asyncio
import json
import socket
import threading
import time
import uuid

import pytest
import uvicorn
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ainterviewer import __version__ as lib_version
from ainterviewer.compat import SCHEMA_VERSION
from ainterviewer.events import (
    GuideUpdated,
    Init,
    InputEvent,
    InputKind,
    InputRequested,
    InterviewEnded,
    MessageEmitted,
    SecurityOverrideAnswer,
    outbound_event_adapter,
)
from ainterviewer.interview_guides import InterviewGuide, LocalizedInterviewGuide
from ainterviewer.interview_guides.types import SecurityOverride
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import (
    InterviewEndReason,
    Interviewer,
    InterviewStatus,
    MessageRole,
    MessageType,
)
from ainterviewer.worker.server import RUNTIME_VERSION
from ainterviewer.worker.server import app as worker_app
from app.api.websockets.handler import UnexpectedFrame, WebsocketMessageHandler
from app.api.websockets.interviews import ai
from app.api.websockets.interviews.ai import UNEXPLAINED_RETRY_AFTER
from app.api.websockets.interviews.events import EventSink
from app.auth import InterviewToken
from app.db.crud import InterviewDataBase
from app.db.tables import (
    Base,
    InterviewTable,
    MessageTable,
    ProjectFolderTable,
    RuntimeVersionTable,
    UserTable,
)
from app.db.triggers import register_trigger_functions
from app.dependencies import get_db
from app.main import app
from app.runtime.payloads import prepare_guide
from app.settings import app_settings
from app.types import InterviewType, RuntimeVersionStatus

PLAIN = {"max_probes_n": 0, "check_if_answered": False, "create_segue": False}


@pytest.fixture(autouse=True)
def short_pauses(monkeypatch):
    """Cuts the pauses the interviewer takes between messages short. Capped
    rather than skipped: the worker shares the process, and its server's loop
    sleeps too."""
    sleep = asyncio.sleep

    async def short(delay, *args, **kwargs):
        await sleep(min(delay, 0.01), *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", short)


def _guide() -> InterviewGuide:
    return InterviewGuide.model_validate(
        {
            "question_sections": [
                {
                    "description": "Section",
                    "questions": [
                        {"main_question": "Free?", **PLAIN},
                        {
                            "main_question": "Agree?",
                            "survey_item": {"type": "likert", "options": ["No", "Yes"]},
                        },
                    ],
                }
            ]
        }
    )


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(scope="module")
def worker_port():
    """The worker app, on a port of its own for the whole module."""
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(worker_app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("The worker did not start")
        time.sleep(0.01)

    yield port

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def worker_url(monkeypatch, worker_port):
    """Every runtime version's worker is the local one."""
    url = f"http://127.0.0.1:{worker_port}"
    monkeypatch.setattr(app_settings.services.runtime, "worker_url", url)
    return url


@pytest.fixture
def engine():
    # One connection, shared with the TestClient's thread: every new
    # connection to `sqlite://` would be a separate, empty database.
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    @event.listens_for(engine, "connect")
    def _enforce(dbapi_connection, _):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    register_trigger_functions(engine)
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def database(engine):
    with Session(engine) as session:
        session.add(
            RuntimeVersionTable(
                version=RUNTIME_VERSION,
                status=RuntimeVersionStatus.SUPPORTED,
                is_default=True,
            )
        )
        session.commit()
        yield InterviewDataBase(session)


@pytest.fixture
def interview(database):
    """A published project's interview, on the default runtime version."""
    user = UserTable(email="a@example.com", password="x", first_name="A")
    folder = ProjectFolderTable(title="f")
    database.session.add_all([user, folder])
    database.session.commit()

    project_id = database.projects.create_project(
        folder_id=folder.id, title="p", owner_id=user.id, default_language="EN"
    )
    database.projects.update_guide(
        project_id, LocalizedInterviewGuide.from_rendered({"EN": _guide()}, "EN")
    )
    published = database.versions.publish(project_id, user.id, None)

    # As the interview route makes it: prepared from the frozen copy.
    runtime_version, payload = database.versions.frozen(project_id, published.id)
    prepared = prepare_guide(runtime_version, payload, "EN")
    created = database.interviews.create_interview(
        project_id=project_id,
        interview_guide=prepared.interview_guide,
        runtime_guide=prepared.runtime_guide,
        runtime_version=prepared.runtime_version,
        interview_type=InterviewType.DISTRIBUTED,
        content_version_id=published.id,
    )
    return project_id, created.id


@pytest.fixture
def client(engine, interview):
    project_id, interview_id = interview

    def _db():
        with Session(engine) as session:
            yield InterviewDataBase(session)

    app.dependency_overrides[get_db] = _db
    client = TestClient(app)
    client.cookies["interview_token"] = InterviewToken(
        project_id=project_id, interview_id=interview_id, interviewer=Interviewer.AI
    ).encode()
    yield client
    app.dependency_overrides.clear()


def next_frame(ws) -> dict:
    """The next frame that is not a progress update."""
    while True:
        frame = ws.receive_json()
        if frame["type"] != "progress":
            return frame


END = {"type": "control", "action": "end"}


def stored(database, interview_id) -> tuple[InterviewTable, list[MessageTable]]:
    database.session.expire_all()
    row = database.session.get(InterviewTable, interview_id)
    messages = database.session.execute(
        select(MessageTable)
        .where(MessageTable.interview_id == interview_id)
        .order_by(MessageTable.message_id)
    )
    return row, list(messages.scalars())


def test_runs_an_interview_on_its_worker(worker_url, client, database, interview):
    _, interview_id = interview

    with client.websocket_connect("/ws/ai") as ws:
        first = next_frame(ws)
        assert (first["type"], first["content"]) == ("message", "Free?")
        ws.send_json({"type": "answer", "content": "Fine"})

        second = next_frame(ws)
        assert second["content"] == "Agree?"
        assert second["survey_item"]["options"] == ["No", "Yes"]
        ws.send_json({"type": "answer", "content": "Yes"})

        assert next_frame(ws) == END

    row, messages = stored(database, interview_id)

    assert row.status == InterviewStatus.COMPLETED
    assert row.runtime_version == RUNTIME_VERSION
    assert row.runtime_lib_versions == [lib_version]
    assert [(m.message_id, m.role, m.content) for m in messages] == [
        (1, MessageRole.ASSISTANT, "Free?"),
        (2, MessageRole.USER, "Fine"),
        (3, MessageRole.ASSISTANT, "Agree?"),
        (4, MessageRole.USER, "Yes"),
        # Where a reconnect, the frontend and the exports see it ended.
        (5, MessageRole.ASSISTANT, CustomToken.end_of_interview),
    ]
    assert messages[2].message_type == MessageType.SURVEY_ITEM
    assert messages[3].message_type == MessageType.SURVEY_ITEM
    # Each question and its answer under the guide ids the engine sent.
    section = row.interview_guide.question_sections[0]
    free, agree = (question.id for question in section.questions)
    assert [(m.section_id, m.question_id) for m in messages] == [
        (section.id, free),
        (section.id, free),
        (section.id, agree),
        (section.id, agree),
        (None, None),
    ]


def test_resumes_where_the_last_session_stopped(
    worker_url, client, database, interview
):
    _, interview_id = interview

    with client.websocket_connect("/ws/ai") as ws:
        assert next_frame(ws)["content"] == "Free?"
        ws.send_json({"type": "answer", "content": "Fine"})
        assert next_frame(ws)["content"] == "Agree?"

    # The respondent left mid-question, which the worker could not report.
    row, _ = stored(database, interview_id)
    assert row.status == InterviewStatus.INACTIVE

    with client.websocket_connect("/ws/ai?initialized=true") as ws:
        # The stored question is not asked again, but the client that kept its
        # chat is told it is the one awaited.
        assert next_frame(ws)["content"] == "Agree?"
        ws.send_json({"type": "answer", "content": "No"})
        assert next_frame(ws) == END

    row, messages = stored(database, interview_id)
    assert row.status == InterviewStatus.COMPLETED
    assert row.runtime_lib_versions == [lib_version, lib_version]
    assert [m.content for m in messages] == [
        "Free?",
        "Fine",
        "Agree?",
        "No",
        CustomToken.end_of_interview,
    ]


def test_keeps_an_audio_answers_recording(worker_url, client, database, interview):
    _, interview_id = interview

    with client.websocket_connect("/ws/ai") as ws:
        next_frame(ws)
        ws.send_json({"type": "answer", "content": "Fine", "audio_filename": "a.webm"})
        assert next_frame(ws)["content"] == "Agree?"

    _, messages = stored(database, interview_id)
    assert (messages[1].message_type, messages[1].audio_file) == (
        MessageType.AUDIO,
        "a.webm",
    )


def test_a_skip_is_stored_as_the_skip_token(worker_url, client, database, interview):
    _, interview_id = interview

    with client.websocket_connect("/ws/ai") as ws:
        next_frame(ws)
        ws.send_json({"type": "skip"})
        assert next_frame(ws)["content"] == "Agree?"

    _, messages = stored(database, interview_id)
    assert messages[1].content == CustomToken.skip_question


def test_an_unreachable_worker_is_worth_waiting_for(
    monkeypatch, client, database, interview
):
    _, interview_id = interview
    monkeypatch.setattr(
        app_settings.services.runtime, "worker_url", f"http://127.0.0.1:{_free_port()}"
    )
    # Each try comes one retry later, so the budget runs out in four.
    tries = iter(range(0, 1000, UNEXPLAINED_RETRY_AFTER))
    monkeypatch.setattr(ai, "_now", lambda: float(next(tries)))

    with client.websocket_connect("/ws/ai") as ws:
        frames = [ws.receive_json() for _ in range(5)]

    # Told at once, on the open socket, and tried again until the budget for
    # a failure nobody explained is spent.
    waiting = {"type": "waiting", "reason": "busy", "retry_after": 15}
    assert frames[:4] == [waiting] * 4
    assert frames[4] == {"type": "error"}
    row, messages = stored(database, interview_id)
    assert (row.status, messages) == (InterviewStatus.INACTIVE, [])


def test_a_worker_for_another_runtime_version_is_refused(
    worker_url, client, database, interview
):
    _, interview_id = interview
    database.session.get(InterviewTable, interview_id).runtime_version = "0.1"
    database.session.commit()

    with client.websocket_connect("/ws/ai") as ws:
        # Misdeployed: waiting will not fix it.
        assert ws.receive_json() == {"type": "error"}

    _, messages = stored(database, interview_id)
    assert messages == []


class Socket:
    """A client socket that sends one frame."""

    def __init__(self, frame: dict):
        self.frame = frame

    async def receive_text(self) -> str:
        return json.dumps(self.frame)


def read_answer(frame: dict, expects: InputKind) -> InputEvent:
    handler = WebsocketMessageHandler(Socket(frame))  # ty:ignore[invalid-argument-type]
    request = InputRequested(message_id=7, expects=expects)
    return asyncio.run(handler.read_answer(request, {}))


def test_a_security_override_is_read_as_its_answer():
    answer = read_answer(
        {"type": "security_override", "answer": "override"},
        InputKind.SECURITY_OVERRIDE,
    )
    assert answer == SecurityOverrideAnswer(
        message_id=7, answer=SecurityOverride.OVERRIDE
    )


@pytest.mark.parametrize(
    ("frame", "expects"),
    [
        ({"type": "answer", "content": "Fine"}, InputKind.SECURITY_OVERRIDE),
        ({"type": "skip"}, InputKind.SECURITY_OVERRIDE),
        ({"type": "security_override", "answer": "accept"}, InputKind.FREE_TEXT),
    ],
)
def test_an_answer_to_something_else_is_refused(frame, expects):
    with pytest.raises(UnexpectedFrame):
        read_answer(frame, expects)


def test_interviews_start_on_the_default_runtime_version(database, interview):
    _, interview_id = interview
    assert database.session.get(InterviewTable, interview_id).runtime_version == (
        RUNTIME_VERSION
    )


# ── what the sink stores and sends ───────────────────────────────────────────


@pytest.mark.anyio
async def test_a_timed_message_a_suggested_probe_and_an_ending_are_kept(
    database, interview
):
    project_id, interview_id = interview
    sent: list[dict] = []

    class Respondent:
        async def send(self, frame):
            sent.append(frame.model_dump(mode="json"))

    sink = EventSink(
        respondent=Respondent(),  # ty:ignore[invalid-argument-type]
        db=database,
        project_id=project_id,
        interview_id=interview_id,
        last_message_id=0,
        time_spent=lambda: 3,
        embedder=None,
    )
    timed = uuid.uuid4()

    for emitted in (
        MessageEmitted(
            message_id=1,
            content="Halfway",
            can_answer=False,
            timed_message_id=timed,
            as_modal=True,
        ),
        MessageEmitted(
            message_id=2,
            content="Why?",
            section=0,
            main_question=0,
            sub_question=1,
            suggested_probe="Why?",
        ),
        InterviewEnded(reason=InterviewEndReason.CONDITION),
    ):
        await sink.handle(emitted.model_dump(mode="json"))

    row, messages = stored(database, interview_id)
    assert [(m.timed_message_id, m.suggested_probe) for m in messages[:2]] == [
        (timed, None),
        (None, "Why?"),
    ]
    assert [(frame["timed"], frame["as_modal"]) for frame in sent[:2]] == [
        (True, True),
        (False, False),
    ]
    assert row.end_reason == InterviewEndReason.CONDITION


# ── a session that stops ─────────────────────────────────────────────────────


class FakeEngine:
    """A worker session whose frames are put on `frames` as it sends them."""

    def __init__(self) -> None:
        self.frames: asyncio.Queue[str] = asyncio.Queue()

    def send_event(self, event) -> None:
        self.frames.put_nowait(event.model_dump_json())

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        return await self.frames.get()

    async def recv(self) -> str:
        return await self.frames.get()

    async def send(self, data) -> None:
        pass


class RecordingSink:
    """Keeps every event, as the sink would store it."""

    def __init__(self) -> None:
        self.events: list = []
        self.audio_files: dict[int, str] = {}
        self.waiting_for_input = False
        self.forwarding = True

    async def handle(self, data):
        event = outbound_event_adapter.validate_python(data)
        self.events.append(event)
        self.waiting_for_input = isinstance(event, InputRequested)
        return event


class LeftRespondent:
    async def read_answer(self, request, audio_files):
        raise WebSocketDisconnect()


def _pump(engine: FakeEngine, sink: RecordingSink, respondent=None):
    return ai._pump(
        engine,  # ty:ignore[invalid-argument-type]
        sink,  # ty:ignore[invalid-argument-type]
        respondent or LeftRespondent(),  # ty:ignore[invalid-argument-type]
        version=RUNTIME_VERSION,
        schema_version=1,
    )


@pytest.mark.anyio
async def test_a_session_cut_short_stores_what_the_worker_still_sends():
    """A reconnect cancels the session between a timed message and the probe
    the engine emitted with it: the probe is stored all the same, so a resume
    can tell it is the one awaited."""
    engine, sink = FakeEngine(), RecordingSink()
    engine.send_event(MessageEmitted(message_id=3, content="Halfway", can_answer=False))
    session = asyncio.create_task(_pump(engine, sink))
    while not sink.events:
        await asyncio.sleep(0)

    session.cancel()
    # Already on its way when the session stopped.
    engine.send_event(
        MessageEmitted(
            message_id=4, content="Why?", section=0, main_question=0, sub_question=1
        )
    )
    engine.send_event(InputRequested(message_id=5, expects=InputKind.FREE_TEXT))

    with pytest.raises(asyncio.CancelledError):
        await session

    assert [type(event).__name__ for event in sink.events] == [
        "MessageEmitted",
        "MessageEmitted",
        "InputRequested",
    ]
    # Not shown to a respondent who left, or who a newer session has.
    assert sink.forwarding is False


@pytest.mark.anyio
async def test_a_session_waiting_on_the_respondent_stops_at_once():
    engine, sink = FakeEngine(), RecordingSink()
    engine.send_event(MessageEmitted(message_id=1, content="Free?"))
    engine.send_event(InputRequested(message_id=2, expects=InputKind.FREE_TEXT))
    started = time.monotonic()

    with pytest.raises(WebSocketDisconnect):
        await _pump(engine, sink)

    # Nothing can be on its way while the worker waits for an answer.
    assert time.monotonic() - started < ai.DRAIN_IDLE


# ── Frozen content ──────────────────────────────────────────────────────────


def test_init_hands_the_worker_its_frozen_content_as_stored():
    frozen = {
        # In the runtime version's own shape, whatever this library's is.
        "guide": {"question_sections": [], "from_the_future": True},
        "agent_configs": {"probing": {"model": "m"}},
        "prompt_overrides": {"probing_agent/system_prompt.jinja": "x"},
    }
    start = ai.SessionStart(
        Init.model_construct(
            project_id=uuid.uuid4(), interview_id=uuid.uuid4(), language="DA"
        ),
        frozen=frozen,
    )

    init = start.for_worker(SCHEMA_VERSION)

    assert {key: init[key] for key in frozen} == frozen
    assert (init["type"], init["language"]) == ("init", "DA")
    assert init["schema_version"] == SCHEMA_VERSION
    assert init["history"] == []


@pytest.mark.anyio
async def test_a_guide_the_engine_extends_is_kept_in_both_shapes(database, interview):
    project_id, interview_id = interview

    class Respondent:
        async def send(self, frame):
            pass

    sink = EventSink(
        respondent=Respondent(),  # ty:ignore[invalid-argument-type]
        db=database,
        project_id=project_id,
        interview_id=interview_id,
        last_message_id=0,
        time_spent=lambda: 0,
        embedder=None,
    )
    extended = _guide()
    # A section of its own: its ids are new.
    extended.question_sections.append(_guide().question_sections[0])
    event = GuideUpdated(guide=extended).model_dump(mode="json")

    await sink.handle(event)

    row, _ = stored(database, interview_id)
    assert row.runtime_guide == event["guide"]
    assert row.interview_guide == extended
