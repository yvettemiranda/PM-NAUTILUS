"""Pace public Gamma reads on a shared market hub, independent of order I/O."""

from asyncio import Lock, sleep
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from time import monotonic


# https://docs.polymarket.com/api-reference/rate-limits
# Even if all requests use the same route, at most 184 starts per ten seconds
# leaves headroom below /tags (200), /markets (300) and /events (500).
REQUESTS_PER_SECOND = 18
BURST = 4
BACKOFF_CAP_SECONDS = 5
COOLDOWN_CAP_SECONDS = 30
RECOVERY_SECONDS = 30


def retry_after_seconds(response):
    """Use the same bounded server hint for page retries and shared cooldown."""
    value = response.headers.get("Retry-After", "")
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 0
    return min(max(0, seconds), COOLDOWN_CAP_SECONDS)


class GammaHttp:
    """One FIFO admission gate for discovery, tags and resolution workers.

    Only the next waiter runs a timer. Never reserve future slots, hold the
    gate across a network request, or create a task per market. A cancelled
    waiter cannot delay its successor or leave a reservation behind.
    """

    def __init__(self):
        self._gate = Lock()
        self._rate = REQUESTS_PER_SECOND
        self._tokens = BURST
        self._updated = monotonic()
        self._cooldown = 0
        self._penalty = 0
        self._recover_at = 0
        self._requests = self._limited = self._errors = 0
        self._last_status = self._last_error_at = self._last_source = None
        self._waits = self._wait_seconds = 0

    async def acquire(self):
        start = monotonic()
        waiting = self._gate.locked()
        async with self._gate:
            while True:
                now = monotonic()
                delay = self._cooldown - now
                if delay <= 0:
                    self._tokens = min(BURST, self._tokens + (now - self._updated) * self._rate)
                    self._updated = now
                    if self._tokens >= 1:
                        self._tokens -= 1
                        self._requests += 1
                        if waiting:
                            self._waits += 1
                            self._wait_seconds += now - start
                        return
                    delay = (1 - self._tokens) / self._rate
                waiting = True
                # A response from an in-flight request may extend the cooldown.
                await sleep(delay)

    def observe(self, source, response):
        now = monotonic()
        if response.is_success:
            if self._rate < REQUESTS_PER_SECOND and now >= self._recover_at:
                self._rate = min(REQUESTS_PER_SECOND, self._rate * 2)
                self._penalty = 0
                self._recover_at = now + RECOVERY_SECONDS
            return
        self._errors += 1
        self._last_status = response.status_code
        self._last_error_at = datetime.now(timezone.utc).isoformat()
        self._last_source = source
        if response.status_code != 429:
            return
        self._limited += 1
        # Several already-started requests can observe the same limit. Count
        # each response but reduce the rate only once per cooldown window.
        if now >= self._cooldown:
            self._rate = max(3, self._rate / 2)
            self._penalty = min(BACKOFF_CAP_SECONDS, max(0.5, 2 * self._penalty))
        self._cooldown = max(
            self._cooldown, now + max(self._penalty, retry_after_seconds(response))
        )
        self._recover_at = self._cooldown + RECOVERY_SECONDS
        # Release a single probe at expiry instead of replaying the full burst.
        self._tokens = 1
        self._updated = self._cooldown

    def diagnostics(self):
        """Hub-lifetime counts. No URL, market identity, headers or response body."""
        return {
            "requests": self._requests,
            "rateLimited": self._limited,
            "httpErrors": self._errors,
            "lastHttpStatus": self._last_status,
            "lastErrorAt": self._last_error_at,
            "lastErrorSource": self._last_source,
            "cooldownSeconds": max(0, ceil(self._cooldown - monotonic())),
            "waitCount": self._waits,
            "waitMs": round(self._wait_seconds * 1000),
            "requestsPerSecond": self._rate,
        }
