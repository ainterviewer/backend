"""The workers: one per runtime version, each running the interview engine of
one library version (`python -m ainterviewer.worker`).

Interview sessions run over a websocket (`run_url`, the relay). The rest of a
worker's API is plain requests that keep no state and call no model --
validating content, preparing an interview's guide -- made by `Worker`
synchronously, from repository code; an async route calls it in a thread.
"""

from typing import Any, Self
from uuid import UUID

import aiohttp
import httpx
from pydantic import BaseModel

from ainterviewer.compat import MIN_SCHEMA_VERSION, SCHEMA_VERSION
from ainterviewer.events import Error

from ..settings import app_settings


class WorkerUnavailable(Exception):
    """A runtime version's worker cannot be used.

    `transient` when it may pass by itself -- the worker is down or
    restarting -- rather than a deployment that is wrong until fixed.
    """

    def __init__(self, version: str, reason: str, *, transient: bool = False):
        self.version = version
        self.transient = transient
        super().__init__(f"Runtime version {version}: {reason}")


class WorkerFailed(Exception):
    """A session ended in the worker's `Error` event: the engine stopped on a
    failure it could name, such as a model that is not there."""

    def __init__(self, version: str, error: Error):
        self.version = version
        self.error = error
        super().__init__(f"Runtime version {version}: {error.code}: {error.detail}")


class WorkerVersion(BaseModel):
    """What a worker says it is, from its `/version`."""

    lib_version: str
    runtime_version: str
    build: str | None = None
    schema_version: int
    chunk_format_version: str


def worker_url(version: str) -> str:
    """The HTTP address of a runtime version's worker.

    By naming convention, so a runtime version needs no address of its own:
    `0.10` is `ainterviewer-worker-0-10`, the preview `0.11-feat-x` is
    `ainterviewer-worker-0-11-feat-x`.
    """
    name = version.replace(".", "-")
    return app_settings.services.runtime.worker_url.format(name=name).rstrip("/")


def run_url(version: str) -> str:
    """The websocket a runtime version's worker runs interview sessions on."""
    return "ws" + worker_url(version).removeprefix("http") + "/run"


def _checked(version: str, worker: WorkerVersion) -> WorkerVersion:
    """`worker`, if it is the runtime version it is addressed as and speaks a
    schema version this backend's library converts: one newer than the
    library knows cannot be read until the backend is upgraded."""
    if worker.runtime_version != version:
        raise WorkerUnavailable(
            version, f"worker reports runtime version {worker.runtime_version}"
        )

    if not MIN_SCHEMA_VERSION <= worker.schema_version <= SCHEMA_VERSION:
        raise WorkerUnavailable(
            version,
            f"worker speaks schema version {worker.schema_version}; this backend "
            f"converts {MIN_SCHEMA_VERSION} to {SCHEMA_VERSION}",
        )

    return worker


async def check_worker(version: str) -> WorkerVersion:
    """The worker for `version`, if it is up and this backend can talk to it
    (`_checked`)."""
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session,
            session.get(f"{worker_url(version)}/version") as response,
        ):
            response.raise_for_status()
            worker = WorkerVersion.model_validate(await response.json())
    except (aiohttp.ClientError, TimeoutError, ValueError) as error:
        raise WorkerUnavailable(
            version, f"worker unreachable ({error})", transient=True
        ) from error

    return _checked(version, worker)


class Problem(BaseModel):
    """Something a worker cannot accept, at a dotted path into what it was
    sent (`guide.question_sections.0.questions.1.foo`)."""

    path: str
    message: str


class Prepared(BaseModel):
    """An interview's own guide, as its worker made it (`Worker.prepare`)."""

    guide: dict[str, Any]
    # The question a guide cut down to a start point now starts at.
    start_question_id: UUID | None = None


class PrepareRefused(Exception):
    """The worker would not prepare the guide: it does not accept it, or the
    start point is not in it."""

    def __init__(self, version: str, problems: list[Problem]):
        self.version = version
        self.problems = problems
        super().__init__(
            f"Runtime version {version}: "
            + "; ".join(f"{p.path}: {p.message}" for p in problems)
        )


#: Each worker build's `/schema`, which never changes for a build.
_schemas: dict[tuple[str, str, str | None], dict[str, Any]] = {}


def http_client(version: str) -> httpx.Client:
    """A client for the HTTP API of `version`'s worker. Tests replace it with
    one on the worker app in process."""
    return httpx.Client(
        base_url=worker_url(version), timeout=httpx.Timeout(10, connect=3)
    )


class Worker:
    """The stateless part of a runtime version's worker: what it is, the
    schema of what it is handed, and the requests that check and prepare
    content. Every call raises `WorkerUnavailable` when the worker cannot be
    used."""

    def __init__(self, version: str):
        self.runtime_version = version
        self._client = http_client(version)
        self._version: WorkerVersion | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._client.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise WorkerUnavailable(
                self.runtime_version, f"worker unreachable ({error})", transient=True
            ) from error

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._request(method, path, **kwargs)
        if response.is_error:
            raise WorkerUnavailable(
                self.runtime_version,
                f"{method} {path} failed with {response.status_code}",
            )
        return response.json()

    def version(self) -> WorkerVersion:
        """What the worker says it is, checked as `check_worker` does."""
        if self._version is None:
            self._version = _checked(
                self.runtime_version,
                WorkerVersion.model_validate(self._json("GET", "/version")),
            )
        return self._version

    def schema(self) -> dict[str, Any]:
        """The JSON Schema of the models this version is handed, by kind
        (`interview_guide`, `agent_configs`)."""
        worker = self.version()
        key = (self.runtime_version, worker.lib_version, worker.build)
        if key not in _schemas:
            _schemas[key] = self._json("GET", "/schema")
        return _schemas[key]

    def validate(self, payload: dict[str, Any]) -> list[Problem]:
        """What of `payload` -- any of `guide`, `agent_configs` and
        `prompt_overrides`, in this version's shape -- this version cannot
        run exactly as given. Empty if it runs all of it."""
        self.version()
        result = self._json("POST", "/validate", json=payload)
        return [Problem.model_validate(problem) for problem in result["problems"]]

    def prepare(
        self,
        guide: dict[str, Any],
        *,
        start_section_id: UUID | None = None,
        start_question_id: UUID | None = None,
        reduce: bool = False,
    ) -> Prepared:
        """One interview's own guide, made from `guide` (in this version's
        shape) by this version's rules: cut to a start point, shuffled, and
        reduced to one probe per question if `reduce`. Raises
        `PrepareRefused`."""
        self.version()
        response = self._request(
            "POST",
            "/prepare",
            json={
                "guide": guide,
                "start_section_id": None
                if start_section_id is None
                else str(start_section_id),
                "start_question_id": None
                if start_question_id is None
                else str(start_question_id),
                "reduce": reduce,
            },
        )
        if response.status_code == 422:
            raise PrepareRefused(
                self.runtime_version,
                [Problem.model_validate(p) for p in response.json()["detail"]],
            )
        if response.is_error:
            raise WorkerUnavailable(
                self.runtime_version,
                f"POST /prepare failed with {response.status_code}",
            )
        return Prepared.model_validate(response.json())
