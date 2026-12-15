"""Bounded monotonic measurements. No trading timestamps or ledger writes."""

from time import monotonic


class StreamTiming:
    """Aggregate across the public sockets of one feed, not per account."""

    def __init__(self):
        self.frames = 0
        self.slow_frames = 0
        self.max_duration = 0.0
        self.max_ping_delay = 0.0

    def processed(self, duration):
        self.frames += 1
        if duration >= 0.1:
            self.slow_frames += 1
        if duration > self.max_duration:
            self.max_duration = duration

    def ping(self, delay):
        self.max_ping_delay = max(self.max_ping_delay, delay)

    def snapshot(self):
        return {
            "frames": self.frames,
            "framesAtLeast100ms": self.slow_frames,
            "maxFrameMs": round(self.max_duration * 1000, 2),
            "maxPingDelayMs": round(self.max_ping_delay * 1000, 2),
        }


class HeldBookGaps:
    """Only track a previously ready held book losing its baseline.

    Repeated disconnects cannot reset the clock. Releasing a cycle abandons
    an open observation instead of treating a settlement as a fresh quote.
    """

    def __init__(self):
        self.pending = {}
        self.restored = 0
        self.longest = 0.0

    def lost(self, tid):
        if tid not in self.pending:
            self.pending[tid] = monotonic()

    def ready(self, tid):
        start = self.pending.pop(tid, None)
        if start is not None:
            self.longest = max(self.longest, monotonic() - start)
            self.restored += 1

    def release(self, tid):
        self.pending.pop(tid, None)

    def snapshot(self):
        age = monotonic() - min(self.pending.values()) if self.pending else 0
        return {
            "waiting": len(self.pending),
            "oldestWaitingMs": round(age * 1000),
            "restored": self.restored,
            "maxRestoredMs": round(self.longest * 1000),
        }
