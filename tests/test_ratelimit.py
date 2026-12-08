"""The backend's own rate limits (`app/ratelimit.py`)."""

import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import ratelimit
from app.errors import add_error_handlers
from app.ratelimit import MemoryRateLimiter, RateLimit, RateLimitExceeded
from app.schemas.common import RateLimitedError
from app.settings import RateLimitSettings, app_settings


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    # The memory storage reads `time.time()` itself, so the clock replaces it
    # for the test rather than being passed in.
    clock = Clock()
    monkeypatch.setattr(time, "time", clock)
    return clock


@pytest.fixture(autouse=True)
def fresh_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ratelimit, "limiter", MemoryRateLimiter())
    # `Settings` is frozen; its sections are not.
    monkeypatch.setattr(app_settings.rate_limit, "enabled", True)
    monkeypatch.setattr(app_settings.rate_limit, "partner_api", "3/minute")


LIMIT = RateLimit("partner_api")


def refused(*key: str) -> RateLimitExceeded:
    with pytest.raises(RateLimitExceeded) as caught:
        LIMIT.hit(*key)
    return caught.value


def test_requests_up_to_the_rate_pass_and_the_next_is_refused(clock: Clock):
    for _ in range(3):
        LIMIT.hit("key")
    error = refused("key")
    assert error.status == 429
    assert error.body()["retry_after"] == 60
    assert error.headers == {"Retry-After": "60"}


def test_retry_after_counts_down_to_when_the_oldest_request_leaves(clock: Clock):
    LIMIT.hit("key")
    clock.advance(20)
    LIMIT.hit("key")
    LIMIT.hit("key")
    clock.advance(15.5)
    # The first request leaves the window 60 s after it was made.
    assert refused("key").body()["retry_after"] == 25


def test_the_window_moves_rather_than_resetting(clock: Clock):
    LIMIT.hit("key")
    clock.advance(30)
    LIMIT.hit("key")
    LIMIT.hit("key")
    clock.advance(31)
    # Only the first has left the window: one more, not three.
    LIMIT.hit("key")
    refused("key")


def test_a_refused_request_is_not_counted(clock: Clock):
    for _ in range(3):
        LIMIT.hit("key")
    for _ in range(10):
        refused("key")
    clock.advance(61)
    for _ in range(3):
        LIMIT.hit("key")


def test_keys_are_counted_separately(clock: Clock):
    for _ in range(3):
        LIMIT.hit("a")
    refused("a")
    LIMIT.hit("b")
    LIMIT.hit("a", "sub")


def test_limits_are_counted_separately(clock: Clock):
    # A limit's counters are kept under its name, before the key.
    limiter = MemoryRateLimiter()
    rate = LIMIT.rate
    for _ in range(3):
        assert limiter.hit(rate, "one", "key")
    assert not limiter.hit(rate, "one", "key")
    assert limiter.hit(rate, "two", "key")


def test_disabled_limits_never_refuse(clock: Clock):
    app_settings.rate_limit.enabled = False
    for _ in range(10):
        LIMIT.hit("key")


def test_the_rate_is_read_from_the_settings_on_each_request(clock: Clock):
    for _ in range(3):
        LIMIT.hit("key")
    app_settings.rate_limit.partner_api = "5/minute"
    LIMIT.hit("key")


def test_a_limit_must_name_a_setting():
    with pytest.raises(ValueError):
        RateLimit("no_such_limit")
    with pytest.raises(ValueError):
        RateLimit("enabled")


def test_a_rate_the_library_cannot_read_stops_startup():
    with pytest.raises(ValidationError):
        RateLimitSettings(partner_api="lots")


def test_an_unknown_limit_in_the_config_stops_startup():
    with pytest.raises(ValidationError):
        RateLimitSettings.model_validate({"partner_apis": "10/minute"})


def test_the_api_answers_429_with_retry_after(clock: Clock):
    app = FastAPI()
    add_error_handlers(app)

    @app.get("/limited")
    def limited() -> None:
        LIMIT.hit("caller")

    client = TestClient(app)
    for _ in range(3):
        assert client.get("/limited").status_code == 200
    response = client.get("/limited")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    body = RateLimitedError.model_validate(response.json())
    assert body.code == "rate_limited"
    assert body.retry_after == 60
