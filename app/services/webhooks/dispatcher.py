"""Background worker that sends queued webhook deliveries.

`update_interview_status` writes deliveries in the transaction of the status
change they report; this drains them. Each cycle returns deliveries stranded
mid-send, claims what is due, posts it, and records the outcome. Every few
minutes it also reports abandoned interviews, and every hour it prunes old
deliveries. See AGENTS.md, "Webhooks and the partner API".

Delivery is at least once: a dispatcher stopped between the partner's
response and the database write sends that delivery again, and the partner
dedupes on its `id`.
"""

import asyncio
import datetime
import hashlib
import hmac
import json
import logging
import random
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import httpx
from sqlalchemy.orm import Session

from ainterviewer.utils import now

from ... import __version__
from ...db.crud import InterviewDataBase
from ...db.repositories.webhook import ClaimedDelivery
from ...settings import WebhookSettings, app_settings
from ..email.mail import email_templates, send_email
from .urls import UnsafeWebhookUrl, resolve_for_send

logger = logging.getLogger(__name__)

#: Waits between attempts: after the first fails, after the second, ... The
#: last repeats if `max_attempts` asks for more. About 22 hours in all.
BACKOFF = (
    datetime.timedelta(minutes=1),
    datetime.timedelta(minutes=5),
    datetime.timedelta(minutes=15),
    datetime.timedelta(hours=1),
    datetime.timedelta(hours=3),
    datetime.timedelta(hours=6),
    datetime.timedelta(hours=12),
)
#: An in-flight delivery older than this was stranded by a dispatcher that
#: stopped mid-send. Well above the longest send (`TIMEOUT`).
LEASE = datetime.timedelta(minutes=2)
TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)
SWEEP_EVERY = 300.0
PRUNE_EVERY = 3600.0
#: The longest `Retry-After` honoured; a partner cannot park a delivery.
MAX_RETRY_AFTER = datetime.timedelta(hours=12)
USER_AGENT = f"AInterviewer-Webhooks/{__version__}"
#: Addresses of one host tried per attempt, so a name resolving to many
#: unreachable ones cannot hold the dispatcher for long (`TIMEOUT.connect`
#: each).
MAX_ADDRESSES = 3


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """The `X-AInterviewer-Signature` value: an HMAC-SHA256 over the
    timestamp and the exact body sent, so a partner can reject replays."""
    digest = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return f"sha256={digest}"


def encode(payload: dict) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()


def backoff(attempts: int, *, jitter: float = 0.1) -> datetime.timedelta:
    """How long to wait after `attempts` failed attempts, give or take
    `jitter`, so a partner coming back is not met by every retry at once."""
    base = BACKOFF[min(attempts, len(BACKOFF)) - 1]
    return base * random.uniform(1 - jitter, 1 + jitter)


def retry_after(response: httpx.Response) -> datetime.timedelta | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        wait = datetime.timedelta(seconds=float(value))
    except ValueError:
        try:
            wait = parsedate_to_datetime(value) - datetime.datetime.now(datetime.UTC)
        except (TypeError, ValueError):
            return None
    return min(max(wait, datetime.timedelta()), MAX_RETRY_AFTER)


@dataclass(frozen=True, kw_only=True)
class Outcome:
    """What one attempt came to."""

    succeeded: bool = False
    #: Worth trying again later; a failure that is not is final.
    retry: bool = False
    response_code: int | None = None
    error: str = ""
    #: How long the partner asked us to wait (`Retry-After`).
    wait: datetime.timedelta | None = None


def classify(response: httpx.Response) -> Outcome:
    code = response.status_code
    if 200 <= code < 300:
        return Outcome(succeeded=True, response_code=code)
    error = f"HTTP {code}: {response.text[:500]}"
    if code >= 500 or code in (408, 429):
        return Outcome(
            retry=True, response_code=code, error=error, wait=retry_after(response)
        )
    # A redirect is not followed -- it would go around the URL check -- and
    # another 4xx says the request itself is refused: retrying changes neither.
    return Outcome(response_code=code, error=error)


def email_configured() -> bool:
    return app_settings.services.email is not None


type SessionFactory = Callable[[], AbstractContextManager[Session]]


def _default_session() -> AbstractContextManager[Session]:
    from ...dependencies import engine

    return Session(engine)


class WebhookDispatcher:
    """Sends queued deliveries; one per process, started in the lifespan.

    Database work is short and synchronous, on the loop, as the embedding
    worker does it; a fresh session per step, never a request's.
    """

    def __init__(
        self,
        settings: WebhookSettings | None = None,
        *,
        session: SessionFactory = _default_session,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Callable = resolve_for_send,
    ):
        self._settings = settings
        self._session = session
        self._transport = transport
        self._resolve = resolve
        self._client: httpx.AsyncClient | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._last_sweep = 0.0
        self._last_prune = 0.0

    @property
    def settings(self) -> WebhookSettings:
        return self._settings or app_settings.services.webhooks

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if not self.settings.enabled:
            logger.info("Webhooks disabled; not starting the dispatcher")
            return
        if self.running:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="webhook-dispatcher")
        logger.info("Webhook dispatcher started")

    async def stop(self) -> None:
        """Let the batch being sent finish, briefly, then cancel. A delivery
        cut off mid-send is recovered by the lease on the next start."""
        if self._task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        finally:
            self._task = None
            await self.aclose()
        logger.info("Webhook dispatcher stopped")

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=TIMEOUT,
                follow_redirects=False,
                transport=self._transport,
                headers={"User-Agent": USER_AGENT},
            )
        return self._client

    async def _run(self) -> None:
        while not self._stop.is_set():
            sent = 0
            try:
                self.housekeeping()
                sent = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # The loop is what must not die; what failed stays queued.
                logger.exception("Webhook dispatcher cycle failed")
            if sent < self.settings.batch_size:
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self.settings.poll_interval_seconds
                    )
                except TimeoutError:
                    pass

    def housekeeping(self, *, force: bool = False) -> None:
        """The abandon sweep and the prune, when they are due."""
        clock = time.monotonic()
        if force or clock - self._last_sweep >= SWEEP_EVERY:
            self._last_sweep = clock
            with self._session() as session:
                swept = InterviewDataBase(session).webhooks.sweep_abandoned(
                    self.settings.abandon_after.to_timedelta()
                )
            if swept:
                logger.info("Reported %s interview(s) abandoned", swept)
        if force or clock - self._last_prune >= PRUNE_EVERY:
            self._last_prune = clock
            with self._session() as session:
                pruned = InterviewDataBase(session).webhooks.prune(
                    datetime.timedelta(days=self.settings.retention_days)
                )
            if pruned:
                logger.info("Pruned %s old webhook deliveries", pruned)

    async def run_once(self) -> int:
        """Recover stranded deliveries, claim what is due, send it, record
        the outcomes. Returns how many were sent."""
        with self._session() as session:
            hooks = InterviewDataBase(session).webhooks
            recovered = hooks.recover_stale(LEASE)
            if recovered:
                logger.warning("Re-queued %s stranded webhook deliveries", recovered)
            claimed = hooks.claim_due(self.settings.batch_size)
        if not claimed:
            return 0
        outcomes = await asyncio.gather(*(self.send(d) for d in claimed))
        for delivery, outcome in zip(claimed, outcomes, strict=True):
            await self.record(delivery, outcome)
        return len(claimed)

    async def send(self, delivery: ClaimedDelivery) -> Outcome:
        """Post one delivery to an address its host resolves to now, checked:
        never to a name that was re-pointed since it was saved.

        The addresses are tried in the resolver's order, moving on only when
        a connection could not be made -- a host with an IPv6 address this
        server cannot reach still gets its delivery over IPv4. Once connected,
        a failure is the attempt's: the partner may have received it.
        """
        try:
            host, addresses = await self._resolve(delivery.url)
        except UnsafeWebhookUrl as error:
            return Outcome(error=str(error))
        except OSError as error:
            return Outcome(retry=True, error=f"Could not resolve: {error}")

        body = encode(delivery.payload)
        timestamp = int(time.time())
        url = httpx.URL(delivery.url)
        headers = {
            "Content-Type": "application/json",
            "Host": url.netloc.decode("ascii"),
            "X-AInterviewer-Event": str(delivery.event),
            "X-AInterviewer-Delivery": str(delivery.id),
            "X-AInterviewer-Timestamp": str(timestamp),
            "X-AInterviewer-Signature": sign(delivery.secret, timestamp, body),
        }
        unreachable = []
        for address in addresses[:MAX_ADDRESSES]:
            try:
                response = await self.client.post(
                    url.copy_with(host=address),
                    content=body,
                    headers=headers,
                    # TLS still verifies the certificate against the name.
                    extensions={"sni_hostname": host},
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                unreachable.append(f"{address}: {type(error).__name__}")
                continue
            except httpx.TimeoutException:
                return Outcome(retry=True, error="Timed out")
            except httpx.HTTPError as error:
                return Outcome(retry=True, error=f"{type(error).__name__}: {error}")
            return classify(response)
        return Outcome(retry=True, error="Could not connect: " + "; ".join(unreachable))

    async def record(self, delivery: ClaimedDelivery, outcome: Outcome) -> None:
        settings = self.settings
        attempts = delivery.attempts + 1
        with self._session() as session:
            hooks = InterviewDataBase(session).webhooks
            if outcome.succeeded:
                hooks.record_success(delivery.id, outcome.response_code or 200)
                return
            if outcome.retry and attempts < settings.max_attempts:
                wait = max(backoff(attempts), outcome.wait or datetime.timedelta())
                hooks.record_retry(
                    delivery.id,
                    now() + wait,
                    response_code=outcome.response_code,
                    error=outcome.error,
                )
                return
            disabled = hooks.record_failure(
                delivery.id,
                response_code=outcome.response_code,
                error=outcome.error,
                disable_after=settings.auto_disable_after,
            )
            if disabled is None:
                return
            folder_id, url, reason = (
                disabled.folder_id,
                disabled.url,
                disabled.disabled_reason,
            )
            recipients = hooks.folder_admins(folder_id)
        logger.warning("Disabled webhook endpoint %s: %s", url, reason)
        await self._tell_admins(recipients, url, reason or "")

    async def _tell_admins(
        self, recipients: list[tuple[str, str]], url: str, reason: str
    ) -> None:
        if not email_configured():
            return
        template = email_templates.get_template("webhook_disabled.jinja")
        for email, first_name in recipients:
            try:
                await send_email(
                    email,
                    "A webhook was disabled",
                    html_content=template.render(
                        recipient_name=first_name, url=url, reason=reason
                    ),
                )
            except Exception:
                logger.exception("Failed to tell %s a webhook was disabled", email)


webhook_dispatcher = WebhookDispatcher()
