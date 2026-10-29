"""The workers: one per runtime version, each running the interview engine of
one library version (`python -m ainterviewer.worker`)."""

import aiohttp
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


async def check_worker(version: str) -> WorkerVersion:
    """The worker for `version`, if it is up and this backend can talk to it.

    It must say it is the runtime version it is addressed as, and speak a
    schema version this backend's library converts: one newer than the
    library knows cannot be read until the backend is upgraded.
    """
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
