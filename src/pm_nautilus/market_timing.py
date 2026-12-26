"""Bounded monotonic measurements. No trading timestamps or ledger writes."""

from bisect import bisect_left
from time import monotonic


class _Latency:
    """Upper bound on the nearest-rank P99, with a fixed amount of memory."""

    limits = tuple(
        n * scale
        for scale in (0.01, 0.1, 1, 10, 100, 1000, 10000)
        for n in (1, 2, 3, 4, 5, 6, 7, 8, 9)
    )

    def __init__(self):
        self.bins = [0] * (len(self.limits) + 1)
        self.count = 0
        self.maximum = 0.0

    def add(self, seconds):
        ms = seconds * 1000
        self.bins[bisect_left(self.limits, ms)] += 1
        self.count += 1
        if ms > self.maximum:
            self.maximum = ms

    def p99(self):
        if not self.count:
            return None
        rank = (99 * self.count + 99) // 100
        for limit, n in zip(self.limits, self.bins):
            rank -= n
            if rank <= 0:
                return round(limit, 2)
        return self.maximum


class StreamTiming:
    """Aggregate across socket tasks, including time spent reconnecting."""

    def __init__(self):
        self.frames = 0
        self.slow_frames = 0
        self.max_duration = 0.0
        self.max_ping_delay = 0.0
        self.scan = _Latency()
        self.regular = _Latency()
        self._started = {}
        self._elapsed = 0.0

    def start_group(self):
        key = object()
        self._started[key] = monotonic()
        return key

    def stop_group(self, key):
        self._elapsed += monotonic() - self._started.pop(key)

    def processed(self, duration, *, scanning=False):
        self.frames += 1
        (self.scan if scanning else self.regular).add(duration)
        if duration >= 0.1:
            self.slow_frames += 1
        if duration > self.max_duration:
            self.max_duration = duration

    def ping(self, delay):
        self.max_ping_delay = max(self.max_ping_delay, delay)

    def snapshot(self):
        now = monotonic()
        return {
            "frames": self.frames,
            "framesAtLeast100ms": self.slow_frames,
            "maxFrameMs": round(self.max_duration * 1000, 2),
            "maxPingDelayMs": round(self.max_ping_delay * 1000, 2),
            "groupSeconds": round(self._elapsed + sum(now - s for s in self._started.values()), 3),
            "scanFrames": self.scan.count,
            "scanP99UpperMs": self.scan.p99(),
            "regularP99UpperMs": self.regular.p99(),
        }


class HeldBookGaps:
    """Measure interruptions of previously ready books while quantity is positive.

    A release ends an outage without counting a settlement as a restored quote.
    No quote content, per-order detail or wall-clock time is retained.
    """

    def __init__(self):
        self.pending = {}
        self.restored = 0
        self.longest = 0.0
        self._latency = _Latency()
        self._held = set()
        self._last_change = monotonic()
        self._held_seconds = self._gap_seconds = 0.0

    def position(self, tid, held):
        if held == (tid in self._held):
            return
        now = monotonic()
        self._held_seconds += (now - self._last_change) * len(self._held)
        self._last_change = now
        if held:
            self._held.add(tid)
        else:
            self._held.remove(tid)
            start = self.pending.pop(tid, None)
            if start is not None:
                self._gap_seconds += now - start

    def lost(self, tid):
        if tid in self._held and tid not in self.pending:
            self.pending[tid] = monotonic()

    def ready(self, tid):
        start = self.pending.pop(tid, None)
        if start is not None:
            duration = monotonic() - start
            self._gap_seconds += duration
            self._latency.add(duration)
            self.longest = max(self.longest, duration)
            self.restored += 1

    def release(self, tid):
        self.position(tid, False)

    def snapshot(self):
        now = monotonic()
        age = now - min(self.pending.values()) if self.pending else 0
        return {
            "waiting": len(self.pending),
            "oldestWaitingMs": round(age * 1000),
            "restored": self.restored,
            "maxRestoredMs": round(self.longest * 1000),
            "p99RestoredUpperMs": self._latency.p99(),
            "heldSeconds": round(
                self._held_seconds + (now - self._last_change) * len(self._held), 3
            ),
            "missingSeconds": round(
                self._gap_seconds + sum(now - t for t in self.pending.values()), 3
            ),
        }
