# FIXME:
# - Do we need different cookies for the AI and Human interviews?

# NOTE:
# - Consider changing to server side events instead of websockets if it
# improves unstable connections

import asyncio
import copy
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.exc import NoResultFound
from uvicorn.config import logger
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from ainterviewer.compat import downgrade_event
from ainterviewer.events import Error, ErrorCode, Init, InputRequested, InterviewEnded
from ainterviewer.exceptions import UnavailableReason
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import InterviewStatus

from ....db.crud import InterviewDataBase
from ....db.repositories.errors import InterviewGoneError, NotPublishedError
from ....dependencies import DBSession
from ....runtime.history import history_records
from ....runtime.payloads import as_agent_configs
from ....runtime.workers import WorkerFailed, WorkerUnavailable, check_worker, run_url
from ....services import inference_warmup
from ....services.embeddings.client import embedding_client
from ....services.embeddings.queue import QueueEmbedder, chunk_queue
from ..auth import authenticate_or_close
from ..handler import WebsocketMessageHandler
from ..manager import session_manager
from ..schemas import ControlFrame, ErrorFrame, ServerFrame, WaitingFrame
from .events import EventSink
from .replay import replay_history, resume_message

#: Agents a test run's interviewer model leaves alone: the synthetic
#: interviewee, whose model the run sets apart, and the image model.
_KEEP_OWN_MODEL = frozenset({"answering", "visual"})


def with_interviewer_model(agent_configs: dict[str, Any], model: str) -> dict[str, Any]:
    """Frozen `agent_configs` with every interview agent on `model`
    (`TestRunTable.interviewer_model`); temperatures and prompts stay.

    Edits the runtime version's own JSON, through the one field every agent's
    config has in every version, `model`."""
    configs = copy.deepcopy(agent_configs)
    for name, config in configs.items():
        if name not in _KEEP_OWN_MODEL and isinstance(config, dict):
            config["model"] = model
    return configs


#: What `Init` carries frozen in the runtime version's own shape, sent as
#: stored: everything else in it is converted to the worker's schema version.
_FROZEN = frozenset({"guide", "agent_configs", "prompt_overrides"})


@dataclass
class SessionStart:
    """The `Init` of one session: the frozen guide, agent configs and prompt
    overrides as the runtime version takes them, and the rest in this
    library's shape."""

    envelope: Init
    frozen: dict[str, Any]

    @property
    def project_id(self):
        return self.envelope.project_id

    @property
    def interview_id(self):
        return self.envelope.interview_id

    def for_worker(self, schema_version: int) -> dict[str, Any]:
        envelope = downgrade_event(
            self.envelope.model_dump(mode="json", exclude=set(_FROZEN)),
            schema_version,
        )
        return {**envelope, **self.frozen}


router = APIRouter(prefix="/ws", tags=["interviews"])


class RestartInterview(Exception):
    pass


#: How long a respondent waits on a model the provider says is coming -- an
#: instance booting, a pool at capacity -- before they are told the interview
#: cannot continue. Over twice the self-hosted model's two-minute cold start.
EXPLAINED_WAIT = 300.0

#: The same for a failure nobody explained: a 5xx, a timeout, a worker that
#: cannot be reached or dropped the session. It may well never pass, so it
#: gets about what the frontend's reconnect cycle used to give it, and is tried
#: again every `UNEXPLAINED_RETRY_AFTER` seconds.
UNEXPLAINED_WAIT = 60.0
UNEXPLAINED_RETRY_AFTER = 15

#: How long a session that has stopped -- the respondent left, or a reconnect
#: took over -- goes on reading its worker without a frame arriving, before it
#: takes the worker to have sent everything it had (`_drain`).
DRAIN_IDLE = 1.0


@dataclass(frozen=True)
class Wait:
    """Try the turn again in `seconds`, while waiting has not passed `budget`."""

    reason: Literal["starting", "busy"]
    seconds: int
    budget: float


def wait_for(exc: Exception) -> Wait | None:
    """How long the failure `exc` is worth waiting out, or None if it is not.

    What the provider said decides, when it said anything: the worker passes
    it on in its `Error` (`reason`, `retry_after`). Our proxy names a starting
    instance, a full pool, and a pool with nothing to start, and only the first
    two are worth waiting for. A model failure nobody explained, and a worker
    that cannot be reached or dropped the session, get a short wait in case it
    passes. Anything else is a refusal, a misdeployment or a bug, none of which
    becomes less of one on the second attempt.
    """
    if isinstance(exc, WorkerFailed):
        error = exc.error
        if error.code != ErrorCode.INFERENCE_UNAVAILABLE:
            return None
        if error.reason is None:
            return Wait("busy", UNEXPLAINED_RETRY_AFTER, UNEXPLAINED_WAIT)
        if error.retry_after is None:
            return None
        reason = "starting" if error.reason is UnavailableReason.STARTING else "busy"
        return Wait(reason, max(error.retry_after, 1), EXPLAINED_WAIT)

    if isinstance(exc, WorkerUnavailable) and exc.transient:
        return Wait("busy", UNEXPLAINED_RETRY_AFTER, UNEXPLAINED_WAIT)

    return None


class _StoredInterview(Protocol):
    @property
    def messages(self) -> Sequence[Any]: ...


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _now() -> float:
    return time.monotonic()


async def run_with_waits[I: _StoredInterview](
    interview: I,
    run: Callable[[I], Awaitable[None]],
    reload: Callable[[], I],
    send: Callable[[ServerFrame], Awaitable[Any]],
    interview_id,
) -> bool:
    """`run` the interview from what is stored, and run it again from what is
    stored then, for as long as its failures are worth waiting out.

    The respondent hears of a wait at once, as a `WaitingFrame` with the
    reason and the time to the next try, and keeps the socket: closing it to
    have the browser reconnect would replay the chat and look like a lost
    connection, which it is not. The turn that failed is run again from the
    stored messages, in a new worker session, as a reconnect would.

    Waiting stops at the failure's budget, counted from the first failure
    since the interview last got further -- a respondent who waited through
    one cold start is not charged for it at the next. Then, or for a failure
    not worth waiting for, the respondent is told the interview cannot go on
    (`ErrorFrame`) and the socket closes cleanly.

    True once a run went to the end, False once the respondent was told it
    cannot. The respondent leaving and the interview being deleted are not
    failures: `WebSocketDisconnect` and `InterviewGoneError` pass through.
    """
    waiting_since: float | None = None
    stored = len(interview.messages)

    while True:
        try:
            await run(interview)
            return True
        except (WebSocketDisconnect, InterviewGoneError):
            raise
        except Exception as e:
            failure = e

        if (wait := wait_for(failure)) is None:
            await _report_failure(send, failure, interview_id)
            return False

        try:
            interview = reload()
        except Exception:
            logger.exception("Interview %s could not be reloaded", interview_id)
            await _report_failure(send, failure, interview_id)
            return False

        now = _now()
        if waiting_since is None or len(interview.messages) > stored:
            waiting_since = now
        stored = len(interview.messages)
        waited = now - waiting_since

        if waited + wait.seconds > wait.budget:
            logger.error(
                "Interview %s gave up after waiting %ds for its model: %s",
                interview_id,
                waited,
                failure,
            )
            await _report_failure(send, failure, interview_id)
            return False

        (logger.warning if waited == 0 else logger.info)(
            "Interview %s waiting %ss for its model (%s, %ds so far): %s",
            interview_id,
            wait.seconds,
            wait.reason,
            waited,
            failure,
        )
        try:
            await send(WaitingFrame(reason=wait.reason, retry_after=wait.seconds))
        except Exception:
            # Nobody left to wait for: the respondent closed the page.
            logger.debug("Interview %s stopped waiting: websocket closed", interview_id)
            return False
        await _pause(wait.seconds)


async def _report_failure(
    send: Callable[[ServerFrame], Awaitable[Any]], exc: Exception, interview_id
) -> None:
    """Tell the respondent the interview cannot go on, and log why.

    Every failure has to reach the client as a frame. An exception that
    escapes the websocket closes it with nothing on it, which the frontend
    cannot tell apart from a dropped connection: it reconnects, the stored
    history replays, the same failure repeats, and the respondent sits in an
    endless "reconnecting" with no error. The detail stays in the log, where
    the person who can act on it will look.
    """
    _log_failure(exc, interview_id)
    try:
        await send(ErrorFrame())
    except Exception:
        logger.debug("Interview failure could not be reported: websocket closed")


def _log_failure(exc: Exception, interview_id) -> None:
    """Say what happened in the detail the person fixing it will need."""
    if isinstance(exc, WorkerFailed):
        # The worker logged its own side, with the traceback for a bug.
        (logger.warning if exc.error.code != ErrorCode.INTERNAL else logger.error)(
            "Interview %s stopped in its worker: %s", interview_id, exc
        )
    elif isinstance(exc, WorkerUnavailable):
        logger.error("Interview %s cannot run: %s", interview_id, exc)
    else:
        # Called once the failure has been caught, so it is passed in.
        logger.error("Unhandled error in interview %s", interview_id, exc_info=exc)


async def _send_redirect(
    respondent: WebsocketMessageHandler, db: InterviewDataBase, project_id, interview_id
) -> None:
    """Tell the frontend where to send the respondent, after the end frame,
    when the project redirects how this interview ended. Nothing for an
    interview that has not ended: a session also returns when it does not
    complete, and `completion_redirect` checks the stored status."""
    frame = db.interviews.completion_redirect(project_id, interview_id)
    if frame is not None:
        await respondent.send(frame)


@router.websocket("/ai")
async def ai_interview_websocket_endpoint(
    *,
    websocket: WebSocket,
    db: DBSession,
    initialized: bool = Query(False),
):
    interview_token = await authenticate_or_close(websocket)
    if interview_token is None:
        return

    project_id = interview_token.project_id
    interview_id = interview_token.interview_id

    session_done = await session_manager.claim(project_id, interview_id)

    try:
        await _run_interview(
            websocket=websocket,
            db=db,
            project_id=project_id,
            interview_id=interview_id,
            initialized=initialized,
        )
    except asyncio.CancelledError:
        # Deliberately cancelled by session_manager: either a newer connection
        # took over this interview, or the interview is being deleted. Close
        # the socket and exit cleanly so uvicorn doesn't log it as an unhandled
        # ASGI exception.
        try:
            if session_manager.ended_by_delete(project_id, interview_id, session_done):
                # The frame a reconnect to a deleted interview gets anyway (see
                # `_run_interview`), so the client starts over instead of
                # reconnecting into an interview that is no longer there.
                await WebsocketMessageHandler(websocket).send(
                    ControlFrame(action="restart")
                )
            await websocket.close()
        except Exception:
            logger.debug("Websocket already closed while cancelling interview")
    finally:
        session_manager.release(project_id, interview_id, session_done)


async def _run_interview(
    *,
    websocket: WebSocket,
    db: InterviewDataBase,
    project_id,
    interview_id,
    initialized: bool,
):
    respondent = WebsocketMessageHandler(websocket)

    # TODO: Implement a better way to handle interview restarts
    try:
        interview = db.interviews.get_interview(
            project_id=project_id,
            interview_id=interview_id,
            full=True,
        )

        if interview.interview_guide is None:
            raise ValueError("interview guide is not set")

        interview_history = interview.messages

    except (NoResultFound, RestartInterview):
        print("creating new interview")
        await respondent.send(ControlFrame(action="restart"))
        return

    # The interview's own language, fixed when it was created. Not a cookie:
    # nothing has set one since the server-rendered routes went, and falling
    # back to the project default ran Danish interviews with English agents.
    language = interview.language

    # The agent configs and prompt overrides the interview runs with, frozen
    # with the version it was created from, so republishing mid-interview
    # does not change how it is probed. Interviews from before versions
    # existed take the published version's.
    try:
        _, payload = db.versions.frozen(
            project_id,
            interview.content_version_id or db.versions.published(project_id).id,
        )
    except (NotPublishedError, ValueError) as error:
        raise RuntimeError(f"Interview {interview_id} has no frozen content") from error

    agent_configs = payload["agent_configs"]
    # A test run comparing models puts every interview agent on its model.
    if interviewer_model := db.tests.interviewer_model(interview_id):
        agent_configs = with_interviewer_model(agent_configs, interviewer_model)

    if interview_history:
        if initialized:
            last_message = interview_history[-1]
            continue_from_history = not (
                last_message.role == "assistant"
                and last_message.content == CustomToken.end_of_interview
            )
            # The client kept its chat, so it is not replayed, but it is told
            # whose turn it is: resend the message the interview waits on.
            if continue_from_history and (
                resumed := resume_message(interview_history, interview.interview_guide)
            ):
                await respondent.send(resumed)
        else:
            messages, continue_from_history = replay_history(
                interview_history=interview_history,
                interview_guide=interview.interview_guide,
            )

            for message in messages:
                await respondent.send(message)

        if not continue_from_history:
            # Finished already: a reload of the end screen still has to leave
            # for the panel, or the respondent is stuck on it.
            await _send_redirect(respondent, db, project_id, interview_id)
            await websocket.close()
            return

    external_params = db.projects.get_external_param_values_for_interview(interview_id)

    # Booting the self-hosted model now, if it is down, overlaps the boot
    # with whatever the respondent reads before the first call: a test's
    # welcome screen, the question in front of someone resuming.
    inference_warmup.warm_up(as_agent_configs(agent_configs, payload["schema_version"]))

    async def run(interview) -> None:
        await _relay(
            respondent=respondent,
            db=db,
            init=SessionStart(
                # The guide is read anew each session: the engine extends it.
                Init.model_construct(
                    project_id=project_id,
                    interview_id=interview_id,
                    language=language,
                    history=history_records(interview.messages),
                    referable_values=external_params or {},
                    previous_time_spent=interview.total_time_spent,
                ),
                frozen={
                    "guide": db.interviews.runtime_guide(project_id, interview_id),
                    "agent_configs": agent_configs,
                    "prompt_overrides": payload["prompt_overrides"],
                },
            ),
            last_message_id=max(
                (message.message_id for message in interview.messages), default=0
            ),
        )

    try:
        if await run_with_waits(
            interview,
            run,
            reload=lambda: db.interviews.get_interview(
                project_id=project_id, interview_id=interview_id, full=True
            ),
            send=respondent.send,
            interview_id=interview_id,
        ):
            await _send_redirect(respondent, db, project_id, interview_id)
    except WebSocketDisconnect:
        pass
    except InterviewGoneError:
        # Deleted while this session was running, and the delete did not end
        # the session first (see InterviewSessionManager.end) -- the foreign
        # key caught the write instead. Same frame as a reconnect to a deleted
        # interview, rather than a service failure the respondent cannot act on.
        logger.info(
            "Interview %s was deleted mid-session; restarting client", interview_id
        )
        try:
            await respondent.send(ControlFrame(action="restart"))
        except Exception:
            logger.debug("Restart could not be sent: websocket closed")


async def _relay(
    *,
    respondent: WebsocketMessageHandler,
    db: InterviewDataBase,
    init: SessionStart,
    last_message_id: int,
) -> None:
    """Run one session of the interview on its runtime version's worker,
    relaying between it and the respondent until it ends.

    The session's status is the backend's to keep, not the worker's: active
    while it runs, completed when the interview ends, inactive however else it
    stops -- a worker that crashes cannot say so.
    """
    project_id, interview_id = init.project_id, init.interview_id

    version = db.runtimes.interview_version(project_id, interview_id)
    worker = await check_worker(version)
    db.runtimes.record_session(project_id, interview_id, worker.lib_version)

    db.interviews.update_interview_status(
        project_id, interview_id, status=InterviewStatus.ACTIVE
    )
    started = time.monotonic()

    sink = EventSink(
        respondent=respondent,
        db=db,
        project_id=project_id,
        interview_id=interview_id,
        last_message_id=last_message_id,
        time_spent=lambda: int(time.monotonic() - started),
        # None when embedding is disabled, unconfigured or not live, which
        # drops the worker's chunks.
        embedder=QueueEmbedder(chunk_queue) if embedding_client.live else None,
    )

    try:
        try:
            engine = await connect(run_url(version), max_size=None)
        except (OSError, InvalidHandshake) as error:
            raise WorkerUnavailable(
                version, f"session refused ({error})", transient=True
            ) from error

        async with engine:
            # Everything sent is in the worker's own schema version.
            await engine.send(json.dumps(init.for_worker(worker.schema_version)))
            try:
                await _pump(
                    engine,
                    sink,
                    respondent,
                    version=version,
                    schema_version=worker.schema_version,
                )
            except ConnectionClosed as error:
                raise WorkerUnavailable(
                    version, f"worker dropped the session ({error})", transient=True
                ) from error
    finally:
        if not sink.ended:
            db.interviews.update_interview_status(
                project_id,
                interview_id,
                status=InterviewStatus.INACTIVE,
                time_spent=sink.time_spent(),
            )


async def _pump(
    engine: ClientConnection,
    sink: EventSink,
    respondent: WebsocketMessageHandler,
    *,
    version: str,
    schema_version: int,
) -> None:
    """Events from the worker to `sink`, and the respondent's answers back,
    until the worker ends the session or either side goes away."""
    requests: asyncio.Queue[InputRequested] = asyncio.Queue()

    async def from_engine() -> None:
        async for frame in engine:
            event = await sink.handle(json.loads(frame))
            if isinstance(event, InputRequested):
                requests.put_nowait(event)
            elif isinstance(event, InterviewEnded):
                return
            elif isinstance(event, Error):
                raise WorkerFailed(version, event)
        raise WorkerUnavailable(version, "worker closed the session", transient=True)

    async def to_engine() -> None:
        while True:
            request = await requests.get()
            answer = await respondent.read_answer(request, sink.audio_files)
            await engine.send(
                json.dumps(
                    downgrade_event(answer.model_dump(mode="json"), schema_version)
                )
            )

    from_task = asyncio.create_task(from_engine())
    tasks = {from_task, asyncio.create_task(to_engine())}
    # Whether the session stops before the worker ended it: the respondent
    # left, or a reconnect cancelled it.
    stopped = True
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        stopped = from_task not in done
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if stopped and not sink.waiting_for_input:
            await asyncio.shield(_drain(engine, sink))

    for task in done:
        task.result()


async def _drain(engine: ClientConnection, sink: EventSink) -> None:
    """Store what the worker still sends once the session has stopped, up to
    the point where it waits on the respondent.

    The engine emits messages that belong together back to back -- timed
    messages and the question they go out with -- and a resume reads only
    what is stored, so a session cut short between them would leave the
    interview unable to tell which question or probe was next. Nothing more is
    sent to the respondent: they left, or a newer session has them. A worker
    still generating, sending nothing for `DRAIN_IDLE`, is left to it: what it
    has not sent yet is generated again on resume.
    """
    sink.forwarding = False
    while True:
        try:
            frame = await asyncio.wait_for(engine.recv(), DRAIN_IDLE)
        except (TimeoutError, ConnectionClosed):
            return
        event = await sink.handle(json.loads(frame))
        if isinstance(event, InputRequested | InterviewEnded | Error):
            return
