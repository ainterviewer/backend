"""Rate limits the backend applies itself.

nginx limits per IP in front of the app (the platform repo). What it cannot
see is who a request is from: an API key, an account, the address an email is
for. Those limits live here, one `RateLimit` each, with their rates in
`[rate_limit]` (`RateLimitSettings`).

Counters are kept in memory, in a moving window, so they are per process like
the content rooms and the interview session registry, and a restart forgets
them. That is acceptable for a limit whose job is to stop a runaway client,
and it keeps the request path off SQLite's write lock. With more than one
worker each counts separately, so a caller gets up to N times the limit; the
`RateLimiter` protocol is the seam for a shared store (Redis) when workers are
added.
"""

import math
import time
from typing import Protocol

from limits import RateLimitItem, parse
from limits.storage import MemoryStorage
from limits.strategies import MovingWindowRateLimiter

from .errors import AppError
from .settings import app_settings
from .types import ErrorCode


class RateLimitExceeded(AppError):
    """429 `rate_limited`, with `Retry-After` and the same in `retry_after`
    (`RateLimitedError` in app/schemas/common.py)."""

    status = 429
    code = ErrorCode.RATE_LIMITED

    def __init__(self, retry_after: int):
        super().__init__(
            "Too many requests. Please try again later.",
            headers={"Retry-After": str(retry_after)},
            retry_after=retry_after,
        )


class RateLimiter(Protocol):
    def hit(self, rate: RateLimitItem, *key: str) -> bool:
        """Count one request for `key`; False if it is past `rate`, in which
        case it is not counted."""
        ...

    def retry_after(self, rate: RateLimitItem, *key: str) -> int:
        """Whole seconds until `key` may make another request, at least 1."""
        ...

    def reset(self) -> None: ...


class MemoryRateLimiter:
    def __init__(self) -> None:
        self._storage = MemoryStorage()
        self._window = MovingWindowRateLimiter(self._storage)

    def hit(self, rate: RateLimitItem, *key: str) -> bool:
        return self._window.hit(rate, *key)

    def retry_after(self, rate: RateLimitItem, *key: str) -> int:
        reset_at = self._window.get_window_stats(rate, *key).reset_time
        return max(1, math.ceil(reset_at - time.time()))

    def reset(self) -> None:
        self._storage.reset()


limiter: RateLimiter = MemoryRateLimiter()


class RateLimit:
    """One limit, named by its field in `RateLimitSettings`. The name also
    keeps its counters apart from every other limit's."""

    def __init__(self, name: str):
        if name == "enabled" or name not in type(app_settings.rate_limit).model_fields:
            raise ValueError(f"No rate limit setting named {name!r}")
        self.name = name

    @property
    def rate(self) -> RateLimitItem:
        # Read at call time, so a test or an operator changing the settings
        # object takes effect without rebuilding the limit.
        return parse(getattr(app_settings.rate_limit, self.name))

    def hit(self, *key: str) -> None:
        """Count one request for `key`, raising `RateLimitExceeded` past the
        rate. Does nothing while `[rate_limit] enabled` is false."""
        if not app_settings.rate_limit.enabled:
            return
        rate = self.rate
        if not limiter.hit(rate, self.name, *key):
            raise RateLimitExceeded(limiter.retry_after(rate, self.name, *key))


#: Per API key, on every partner API request.
PARTNER_API = RateLimit("partner_api")
