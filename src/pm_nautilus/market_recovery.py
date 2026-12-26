"""Socket-local timing for Nex snapshot requests. No trading state or frame queue."""

from math import inf


class SnapshotRequests:
    """Coalesce a burst without postponing the first request indefinitely.

    The caller invalidates books synchronously. Keep only IDs and deadlines,
    never prices or deltas. Discard this object with its connection.
    """

    BATCH_SECONDS = 0.04
    MIN_INTERVAL = 0.25
    FIRST_RETRY = 2.0
    MAX_RETRY = 30.0

    def __init__(self):
        self.deadline = inf
        self._requests = {}
        self._cooldown = {}
        self._batch_deadline = -inf

    def __contains__(self, tid):
        return tid in self._requests

    def add(self, ids, now):
        if now >= self._batch_deadline:
            self._batch_deadline = now + self.BATCH_SECONDS
        for tid in ids:
            # A second gap soon after a snapshot should not start a tight
            # unsubscribe/subscribe loop. Don't delay other assets for it.
            due = max(self._batch_deadline, self._cooldown.get(tid, -inf))
            self._requests[tid] = due, 0
            self.deadline = min(self.deadline, due)

    def collect(self, now, missing, *, periodic=False):
        """Recheck membership and readiness under the subscription lock."""
        batch = []
        retries = 0
        self.deadline = inf
        # Keep a recent send time even if a recovered asset is dropped here.
        self._cooldown = {k: t for k, t in self._cooldown.items() if t > now}
        for tid, (due, delay) in tuple(self._requests.items()):
            if tid not in missing:
                del self._requests[tid]
                continue
            if due <= now:
                batch.append(tid)
                retries += bool(delay)
                delay = min(self.MAX_RETRY, delay * 2 or self.FIRST_RETRY)
                due = now + delay
                self._requests[tid] = due, delay
                self._cooldown[tid] = now + self.MIN_INTERVAL
            self.deadline = min(self.deadline, due)
        # Startup and metadata refreshes still use the regular recovery pass.
        # Don't send a second pair for assets already on the Nex retry clock.
        regular = missing.difference(self._requests) if periodic else set()
        return sorted(regular.union(batch)), len(batch), retries
