"""LIVE single-order writes only. No public reads, TEST orders or settlement."""

from email.utils import parsedate_to_datetime
from math import ceil, isfinite
from threading import Lock
from time import monotonic_ns, time

import httpx
from py_clob_client_v2.client import ClobClient
from py_clob_client_v2.endpoints import CANCEL, POST_ORDER
from py_clob_client_v2.exceptions import PolyApiException
from py_clob_client_v2.http_helpers import helpers

_NS = 1_000_000_000


class WriteDeferred(Exception):
    """The local bucket refused admission before the SDK write was called."""


def _retry_ns(value):
    # Do not truncate a server cooldown to the public Gamma retry cap.
    try:
        seconds = float(value)
    except (ValueError, TypeError, OverflowError):
        try:
            seconds = parsedate_to_datetime(str(value)).timestamp() - time()
        except (ValueError, TypeError, OverflowError, OSError):
            return _NS
    if not isfinite(seconds) or seconds <= 0:
        return _NS
    whole = int(seconds)
    return whole * _NS + ceil((seconds - whole) * _NS)


class WriteBucket:
    """Thread-safe admission at worker start. Never hold a lock across I/O."""

    def __init__(self, rate, burst, clock=monotonic_ns):
        self._clock = clock
        self._lock = Lock()
        self._rate = rate
        self._tokens = self._capacity = burst * _NS
        self._updated = clock()

    def delay(self, *, take=False):
        with self._lock:
            now = self._clock()
            if now < self._updated:
                # Only the sleep slice is bounded. Recheck after every wake.
                return min(self._updated - now, _NS) / _NS
            self._tokens = min(self._capacity, self._tokens + (now - self._updated) * self._rate)
            self._updated = now
            if self._tokens < _NS:
                return (_NS - self._tokens) / (self._rate * _NS)
            if take:
                self._tokens -= _NS
            return 0

    def call(self, operation, *args, **kwargs):
        if self.delay(take=True):
            raise WriteDeferred
        try:
            return operation(*args, **kwargs)
        except PolyApiException as exc:
            if exc.status_code == 429:
                wait = _retry_ns(getattr(exc, "retry_after", None))
                with self._lock:
                    self._updated = max(self._updated, self._clock() + wait)
                    self._tokens = _NS  # One probe at expiry, not a fresh burst.
            raise


class TradeLimits:
    def __init__(self):
        # Standard through Jan 13, 2027 and Public thereafter both refill
        # at 40/80. Keep the smaller order burst and one second of cancels.
        # https://docs.polymarket.com/trading/volume-tiers
        self.orders = WriteBucket(40, 60)
        self.cancels = WriteBucket(80, 80)


class LiveClobClient(ClobClient):
    """Retain Retry-After on /order without modifying global SDK hooks."""

    # One LIVE owner at a time. Recreating the client must not reset cooldown.
    trade_limits = TradeLimits()

    def _write(self, method, endpoint, headers, data, params):
        # The pinned SDK signs and serializes before _post/_delete. Reuse its
        # HTTP/2 pool and headers, retaining the one hint PolyApiException drops.
        if not isinstance(data, str):
            raise ValueError("Expected a serialized CLOB order")
        try:
            response = helpers._http_client.request(
                method=method,
                url=endpoint,
                headers=helpers._overload_headers(method, headers),
                content=data.encode("utf-8"),
                params=params,
            )
        except httpx.RequestError as exc:
            raise PolyApiException(error_msg="Request exception!") from exc
        if response.status_code != 200:
            error = PolyApiException(response)
            error.retry_after = response.headers.get("Retry-After")
            raise error
        try:
            return response.json()
        except ValueError:
            return response.text

    def _post(self, endpoint, headers=None, data=None, params=None):
        if endpoint == self.host + POST_ORDER:
            return self._write("POST", endpoint, headers, data, params)
        return super()._post(endpoint, headers, data, params)

    def _delete(self, endpoint, headers=None, data=None, params=None):
        if endpoint == self.host + CANCEL:
            return self._write("DELETE", endpoint, headers, data, params)
        return super()._delete(endpoint, headers, data, params)
