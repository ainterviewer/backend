"""Sending queued webhook deliveries: signing, retries, giving up, disabling
endpoints, the lease, the abandon sweep and pruning. And the URL check that
keeps a webhook from reaching our own network."""

import asyncio
import datetime
import hashlib
import hmac
import json

import httpx
import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.types import InterviewStatus
from ainterviewer.utils import now
from app.db.crud import InterviewDataBase
from app.db.sqlite import register_sqlite
from app.db.tables import (
    CollaboratorTable,
    InterviewTable,
    ProjectFolderTable,
    ProjectTable,
    UserTable,
    WebhookDeliveryTable,
    WebhookEndpointTable,
)
from app.services.webhooks import dispatcher as dispatcher_module
from app.services.webhooks.dispatcher import LEASE, WebhookDispatcher, sign
from app.services.webhooks.urls import (
    UnsafeWebhookUrl,
    is_public_address,
    parse_webhook_url,
    resolve_for_send,
    validate_webhook_url,
)
from app.settings import WebhookSettings, app_settings
from app.types import CollaboratorRole, DeliveryStatus, InterviewType, WebhookEvent
from tests.helpers import create_schema

URL = "https://partner.example/hooks/ainterviewer"
ADDRESS = "93.184.216.34"


async def resolve(url):
    return "partner.example", [ADDRESS]


class Receiver:
    """A partner's endpoint: answers with what it is told to, and keeps
    every request."""

    def __init__(self, *responses):
        self.responses = list(responses) or [httpx.Response(200)]
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = (
            self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        )
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def setup():
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    register_sqlite(engine)
    create_schema(engine)
    with Session(engine) as session:
        admin = UserTable(email="admin@example.com", password="x", first_name="Ada")
        editor = UserTable(email="editor@example.com", password="x", first_name="Ed")
        folder = ProjectFolderTable(title="f")
        project = ProjectTable(title="p", folder=folder, owner=admin)
        session.add_all(
            [
                admin,
                editor,
                folder,
                project,
                CollaboratorTable(
                    user=admin, folder=folder, role=CollaboratorRole.ADMIN
                ),
                CollaboratorTable(
                    user=editor, folder=folder, role=CollaboratorRole.EDITOR
                ),
            ]
        )
        session.commit()
        db = InterviewDataBase(session)
        endpoint = db.webhooks.create_endpoint(folder.id, URL, list(WebhookEvent))
        yield {
            "engine": engine,
            "session": session,
            "db": db,
            "folder": folder,
            "project": project,
            "endpoint": endpoint,
        }


def dispatcher(setup, receiver, **settings) -> WebhookDispatcher:
    return WebhookDispatcher(
        WebhookSettings(**settings),
        session=lambda: Session(setup["engine"]),
        transport=httpx.MockTransport(receiver),
        resolve=resolve,
    )


def start_interview(setup, **kwargs) -> InterviewTable:
    session, project = setup["session"], setup["project"]
    interview = InterviewTable(
        project=project,
        interview_guide=InterviewGuide(),
        type=InterviewType.DISTRIBUTED,
        **kwargs,
    )
    session.add(interview)
    session.commit()
    setup["db"].update_interview_status(
        project.id, interview.id, status=InterviewStatus.ACTIVE
    )
    return interview


def deliveries(setup) -> list[WebhookDeliveryTable]:
    session = setup["session"]
    session.expire_all()
    return list(
        session.scalars(
            select(WebhookDeliveryTable).order_by(WebhookDeliveryTable.created_at)
        )
    )


def make_due(setup) -> None:
    session = setup["session"]
    session.execute(
        update(WebhookDeliveryTable).values(
            next_attempt_at=now() - datetime.timedelta(seconds=1)
        )
    )
    session.commit()


# ── Sending ────────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_a_delivery_is_signed_over_the_exact_body_sent(setup):
    start_interview(setup, external_params={"rid": "R1"})
    receiver = Receiver()

    assert await dispatcher(setup, receiver).run_once() == 1

    [request] = receiver.requests
    [delivery] = deliveries(setup)
    timestamp = request.headers["X-AInterviewer-Timestamp"]
    expected = hmac.new(
        setup["endpoint"].secret.encode(),
        f"{timestamp}.".encode() + request.content,
        hashlib.sha256,
    ).hexdigest()
    assert request.headers["X-AInterviewer-Signature"] == f"sha256={expected}"
    assert request.headers["X-AInterviewer-Event"] == "interview.started"
    assert request.headers["X-AInterviewer-Delivery"] == str(delivery.id)
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == delivery.payload
    assert delivery.status == DeliveryStatus.SUCCEEDED
    assert delivery.attempts == 1
    assert delivery.delivered_at is not None


@pytest.mark.anyio
async def test_it_connects_to_the_checked_address_under_the_partners_name(setup):
    start_interview(setup)
    receiver = Receiver()

    await dispatcher(setup, receiver).run_once()

    [request] = receiver.requests
    assert request.url.host == ADDRESS
    assert request.url.path == "/hooks/ainterviewer"
    assert request.headers["Host"] == "partner.example"
    assert request.extensions["sni_hostname"] == "partner.example"


@pytest.mark.anyio
async def test_an_unreachable_address_falls_back_to_the_next(setup):
    start_interview(setup)

    def receiver(request):
        if request.url.host == "2001:db8::1":
            raise httpx.ConnectError("Network is unreachable")
        return httpx.Response(200)

    async def dual_stack(url):
        return "partner.example", ["2001:db8::1", ADDRESS]

    sender = dispatcher(setup, receiver)
    sender._resolve = dual_stack
    await sender.run_once()

    assert deliveries(setup)[0].status == DeliveryStatus.SUCCEEDED


@pytest.mark.anyio
async def test_no_reachable_address_is_retried(setup):
    start_interview(setup)

    def receiver(request):
        raise httpx.ConnectError("Network is unreachable")

    async def dual_stack(url):
        return "partner.example", ["2001:db8::1", ADDRESS]

    sender = dispatcher(setup, receiver)
    sender._resolve = dual_stack
    await sender.run_once()

    [delivery] = deliveries(setup)
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.last_error is not None
    assert "2001:db8::1" in delivery.last_error
    assert ADDRESS in delivery.last_error


def test_sign_matches_an_independent_hmac():
    body = b'{"id":"x"}'
    digest = hmac.new(b"s3cret", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert sign("s3cret", 1700000000, body) == f"sha256={digest}"


# ── Outcomes ───────────────────────────────────────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(503),
        httpx.Response(408),
        httpx.Response(429),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
    ],
)
async def test_server_errors_and_timeouts_are_retried_later(setup, response):
    start_interview(setup)

    await dispatcher(setup, Receiver(response)).run_once()

    [delivery] = deliveries(setup)
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.attempts == 1
    wait = delivery.next_attempt_at - now()
    assert datetime.timedelta(seconds=50) < wait < datetime.timedelta(seconds=70)
    assert delivery.last_error


@pytest.mark.anyio
async def test_the_wait_grows_with_each_attempt(setup):
    start_interview(setup)
    sender = dispatcher(setup, Receiver(httpx.Response(500)))

    waits = []
    for _ in range(3):
        make_due(setup)
        await sender.run_once()
        waits.append(deliveries(setup)[0].next_attempt_at - now())

    assert waits[0] < waits[1] < waits[2]
    assert waits[2] > datetime.timedelta(minutes=13)


@pytest.mark.anyio
async def test_retry_after_is_honoured_when_longer(setup):
    start_interview(setup)

    await dispatcher(
        setup, Receiver(httpx.Response(429, headers={"Retry-After": "600"}))
    ).run_once()

    wait = deliveries(setup)[0].next_attempt_at - now()
    assert wait > datetime.timedelta(seconds=590)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400),
        httpx.Response(401),
        httpx.Response(404),
        # Not followed: it would go around the URL check.
        httpx.Response(302, headers={"Location": "http://169.254.169.254/"}),
    ],
)
async def test_refusals_and_redirects_fail_at_once(setup, response):
    start_interview(setup)
    receiver = Receiver(response)

    await dispatcher(setup, receiver).run_once()

    [delivery] = deliveries(setup)
    assert delivery.status == DeliveryStatus.FAILED
    assert delivery.last_response_code == response.status_code
    assert len(receiver.requests) == 1


@pytest.mark.anyio
async def test_a_delivery_fails_once_its_attempts_run_out(setup):
    start_interview(setup)
    sender = dispatcher(setup, Receiver(httpx.Response(500)), max_attempts=3)

    for _ in range(3):
        make_due(setup)
        await sender.run_once()

    [delivery] = deliveries(setup)
    assert delivery.status == DeliveryStatus.FAILED
    assert delivery.attempts == 3


@pytest.mark.anyio
async def test_an_address_no_longer_public_fails_without_sending(setup):
    start_interview(setup)
    receiver = Receiver()

    async def repointed(url):
        raise UnsafeWebhookUrl("partner.example resolves to 10.0.0.1")

    sender = dispatcher(setup, receiver)
    sender._resolve = repointed
    await sender.run_once()

    assert receiver.requests == []
    assert deliveries(setup)[0].status == DeliveryStatus.FAILED


# ── Endpoints that keep failing ────────────────────────────────────────────


@pytest.mark.anyio
async def test_an_endpoint_is_disabled_after_enough_failed_deliveries(
    setup, monkeypatch
):
    sent = []

    async def fake_send_email(recipient, subject, **kwargs):
        sent.append((recipient, subject, kwargs["html_content"]))

    monkeypatch.setattr(dispatcher_module, "send_email", fake_send_email)
    monkeypatch.setattr(dispatcher_module, "email_configured", lambda: True)
    for _ in range(3):
        start_interview(setup)

    await dispatcher(
        setup, Receiver(httpx.Response(410)), auto_disable_after=3
    ).run_once()

    session = setup["session"]
    session.expire_all()
    endpoint = session.get(WebhookEndpointTable, setup["endpoint"].id)
    assert not endpoint.enabled
    assert endpoint.disabled_reason.startswith("3 deliveries in a row failed")
    # The folder's admins only, once.
    assert [(r, s) for r, s, _ in sent] == [
        ("admin@example.com", "A webhook was disabled")
    ]
    assert "Hello Ada" in sent[0][2]
    assert URL in sent[0][2]


@pytest.mark.anyio
async def test_retries_do_not_count_towards_disabling(setup):
    for _ in range(5):
        start_interview(setup)

    await dispatcher(
        setup, Receiver(httpx.Response(503)), auto_disable_after=3
    ).run_once()

    session = setup["session"]
    session.expire_all()
    assert session.get(WebhookEndpointTable, setup["endpoint"].id).enabled


@pytest.mark.anyio
async def test_a_success_starts_the_failure_count_afresh(setup):
    sender = dispatcher(
        setup,
        Receiver(httpx.Response(400), httpx.Response(400), httpx.Response(200)),
        auto_disable_after=3,
        batch_size=1,
    )
    for _ in range(3):
        start_interview(setup)
        await sender.run_once()

    session = setup["session"]
    session.expire_all()
    endpoint = session.get(WebhookEndpointTable, setup["endpoint"].id)
    assert endpoint.enabled
    assert endpoint.consecutive_failures == 0


@pytest.mark.anyio
async def test_a_disabled_endpoints_deliveries_wait_until_it_is_enabled(setup):
    db = setup["db"]
    start_interview(setup)
    db.webhooks.set_enabled(setup["endpoint"].id, False, "paused")
    receiver = Receiver()
    sender = dispatcher(setup, receiver)

    assert await sender.run_once() == 0
    assert deliveries(setup)[0].status == DeliveryStatus.PENDING

    db.webhooks.set_enabled(setup["endpoint"].id, True)
    assert await sender.run_once() == 1


def test_a_disabled_endpoint_is_not_queued_new_events(setup):
    setup["db"].webhooks.set_enabled(setup["endpoint"].id, False, "paused")

    start_interview(setup)

    assert deliveries(setup) == []


# ── Claims and the lease ───────────────────────────────────────────────────


def test_a_delivery_is_claimed_once(setup):
    start_interview(setup)
    start_interview(setup)
    with Session(setup["engine"]) as one, Session(setup["engine"]) as two:
        first = InterviewDataBase(one).webhooks.claim_due(10)
        second = InterviewDataBase(two).webhooks.claim_due(10)

    assert len(first) == 2
    assert second == []


def test_a_claim_past_its_lease_goes_back_to_the_queue(setup):
    start_interview(setup)
    hooks = setup["db"].webhooks
    [claimed] = hooks.claim_due(10)

    assert hooks.recover_stale(LEASE) == 0
    session = setup["session"]
    session.execute(
        update(WebhookDeliveryTable).values(
            claimed_at=now() - LEASE - datetime.timedelta(seconds=1)
        )
    )
    session.commit()
    assert hooks.recover_stale(LEASE) == 1

    [delivery] = deliveries(setup)
    assert delivery.id == claimed.id
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.claimed_at is None


# ── Test deliveries ────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_a_test_delivery_describes_an_interview_that_does_not_exist(setup):
    setup["db"].webhooks.enqueue_test(setup["endpoint"].id)
    receiver = Receiver()

    await dispatcher(setup, receiver).run_once()

    [request] = receiver.requests
    body = json.loads(request.content)
    assert body["event"] == "interview.completed"
    assert body["data"]["interview_id"].startswith("00000000-")
    assert deliveries(setup)[0].interview_id is None


# ── The abandon sweep ──────────────────────────────────────────────────────


def idle(setup, interview, hours, status=InterviewStatus.INACTIVE):
    session = setup["session"]
    session.execute(
        update(InterviewTable)
        .where(InterviewTable.id == interview.id)
        .values(status=status, last_updated=now() - datetime.timedelta(hours=hours))
    )
    session.commit()


def abandoned(setup) -> list:
    return [
        d.interview_id
        for d in deliveries(setup)
        if d.event == WebhookEvent.INTERVIEW_ABANDONED
    ]


def test_an_idle_started_interview_is_reported_abandoned_once(setup):
    interview = start_interview(setup)
    idle(setup, interview, hours=25)
    before = setup["session"].get(InterviewTable, interview.id).last_updated
    hooks = setup["db"].webhooks

    assert hooks.sweep_abandoned(datetime.timedelta(hours=24)) == 1
    assert hooks.sweep_abandoned(datetime.timedelta(hours=24)) == 0

    assert abandoned(setup) == [interview.id]
    setup["session"].expire_all()
    row = setup["session"].get(InterviewTable, interview.id)
    assert row.abandoned_notified_at is not None
    assert row.last_updated == before


def test_it_is_not_reported_again_after_a_resume_and_another_idle_spell(setup):
    db, project = setup["db"], setup["project"]
    interview = start_interview(setup)
    idle(setup, interview, hours=25)
    db.webhooks.sweep_abandoned(datetime.timedelta(hours=24))

    db.update_interview_status(project.id, interview.id, status=InterviewStatus.ACTIVE)
    idle(setup, interview, hours=25)
    db.webhooks.sweep_abandoned(datetime.timedelta(hours=24))

    assert abandoned(setup) == [interview.id]


@pytest.mark.parametrize(
    ("hours", "status"),
    [
        (2, InterviewStatus.INACTIVE),
        (25, InterviewStatus.COMPLETED),
        # Someone is connected.
        (25, InterviewStatus.ACTIVE),
    ],
)
def test_recent_completed_and_connected_interviews_are_not_abandoned(
    setup, hours, status
):
    interview = start_interview(setup)
    idle(setup, interview, hours=hours, status=status)

    assert setup["db"].webhooks.sweep_abandoned(datetime.timedelta(hours=24)) == 0


def test_an_interview_never_opened_is_not_abandoned(setup):
    session = setup["session"]
    interview = InterviewTable(
        project=setup["project"],
        interview_guide=InterviewGuide(),
        type=InterviewType.DISTRIBUTED,
        last_updated=now() - datetime.timedelta(days=3),
    )
    session.add(interview)
    session.commit()

    assert setup["db"].webhooks.sweep_abandoned(datetime.timedelta(hours=24)) == 0


# ── Pruning ────────────────────────────────────────────────────────────────


def test_old_deliveries_are_pruned_but_not_one_being_sent(setup):
    start_interview(setup)
    start_interview(setup)
    session, hooks = setup["session"], setup["db"].webhooks
    session.execute(
        update(WebhookDeliveryTable).values(
            created_at=now() - datetime.timedelta(days=40)
        )
    )
    session.commit()
    [in_flight, _] = deliveries(setup)
    in_flight.status = DeliveryStatus.IN_FLIGHT
    session.commit()

    assert hooks.prune(datetime.timedelta(days=30)) == 1
    assert [d.id for d in deliveries(setup)] == [in_flight.id]


# ── The loop ───────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_the_running_dispatcher_sends_and_stops_cleanly(setup):
    start_interview(setup)
    receiver = Receiver()
    sender = dispatcher(setup, receiver, poll_interval_seconds=0.01)

    await sender.start()
    for _ in range(100):
        if receiver.requests:
            break
        await asyncio.sleep(0.01)
    await sender.stop()

    assert len(receiver.requests) == 1
    assert not sender.running


@pytest.mark.anyio
async def test_a_disabled_dispatcher_does_not_start(setup):
    sender = dispatcher(setup, Receiver(), enabled=False)

    await sender.start()

    assert not sender.running


# ── The URL check ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("93.184.216.34", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("127.0.0.1", False),
        ("10.0.0.1", False),
        ("172.16.5.4", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("0.0.0.0", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("fc00::1", False),
        ("fe80::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:169.254.169.254", False),
    ],
)
def test_public_addresses(address, public):
    assert is_public_address(address) is public


@pytest.mark.parametrize(
    "url",
    [
        "http://partner.example/hook",
        "ftp://partner.example/hook",
        "https://user:pass@partner.example/hook",
        "https:///hook",
        "https://partner.example:99999/hook",
    ],
)
def test_malformed_and_plain_http_urls_are_refused(url):
    with pytest.raises(UnsafeWebhookUrl):
        parse_webhook_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.1/hook",
        "https://[::1]/hook",
        "https://[::ffff:127.0.0.1]/hook",
        "https://localhost/hook",
    ],
)
def test_urls_reaching_our_own_network_are_refused(url):
    with pytest.raises(UnsafeWebhookUrl):
        validate_webhook_url(url)


@pytest.mark.anyio
async def test_a_name_resolving_to_a_private_address_is_refused_at_send(monkeypatch):
    async def private(host, port, **kwargs):
        return [(2, 1, 6, "", ("10.1.2.3", port))]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", private)

    with pytest.raises(UnsafeWebhookUrl, match="10.1.2.3"):
        await resolve_for_send("https://partner.example/hook")


def test_private_urls_are_allowed_only_when_configured(monkeypatch):
    monkeypatch.setattr(app_settings.services.webhooks, "allow_private_urls", True)

    assert validate_webhook_url("http://localhost:9000/hook")
