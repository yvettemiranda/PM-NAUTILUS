"""Public order book continuity and bounded lifecycle hints, independent of orders.

https://docs.polymarket.com/nex/market-feed-sequencing
The publisher mirrors sequence numbers across outcomes; subscriptions and
snapshots are per asset. Only the socket owner filters frames, before fanout.
"""

from collections import Counter
from time import monotonic

from .market_timing import StreamTiming


class MarketFeed:
    def __init__(self):
        self.counts = Counter()
        self.timing = StreamTiming()
        self.pending_since = None
        self.next_hint_scan = 0
        self.next_resolution = 0

    def diagnostics(self, groups):
        result = {"groups": groups, "groupCount": len(groups)}
        if self.counts:
            result["feed"] = dict(self.counts)
        if self.timing.frames or self.timing.max_ping_delay:
            result["timing"] = self.timing.snapshot()
        return result

    def closed_connection(self, exc, observation=None):
        """Classify the initiator only. An echoed 1011 isn't a local timeout."""
        sent, received = exc.sent, exc.rcvd
        if received and (not sent or exc.rcvd_then_sent):
            key = "peerGoingAway" if received.code == 1001 else "peerOtherCloses"
        elif sent and sent.code == 1011 and sent.reason == "keepalive ping timeout":
            key = "keepaliveTimeouts"
        elif not sent:
            key = "transportLosses"
        else:
            key = "otherLocalCloses"
        self.counts[key] += 1
        if key == "keepaliveTimeouts" and observation is not None:
            self.counts["keepalive" + observation["signal"]] += 1
            return observation

    def hint(self, kind):
        """Don't postpone indefinitely when one event appears on many sockets."""
        now = monotonic()
        if self.pending_since is None:
            self.pending_since = now
        if kind == "new_market":
            self.counts["newMarketHints"] += 1
            return False
        self.counts["resolvedHints"] += 1
        if now < self.next_resolution:
            return False
        self.next_resolution = now + 5
        return True

    def scan_due(self):
        if self.pending_since is None:
            return False
        now = monotonic()
        return now >= self.next_hint_scan and now >= self.pending_since + 2

    def scan_started(self):
        if self.pending_since is not None:
            self.counts["hintScans"] += 1
        self.pending_since = None

    def scan_finished(self):
        # A full Gamma traversal can be expensive. Bound even persistent bursts
        # and failed attempts; periodic scans continue on their own schedule.
        self.next_hint_scan = monotonic() + 180

    @staticmethod
    def _cursor(row, *, snapshot=False):
        epoch = row.get("epoch")
        if epoch is None or epoch == "":
            return None  # legacy feed or an unsequenced cached snapshot
        seq = row.get("seq")
        if not isinstance(epoch, str) or type(seq) is not int or seq < (0 if snapshot else 1):
            return False
        return epoch, seq

    @staticmethod
    def _set_cursor(book, cursor):
        previous = book._feed_cursor
        if cursor is None:
            # An unsequenced subscription snapshot lets the first valid
            # delta establish the publisher again, including a prior epoch.
            book._feed_retired_epochs = ()
        elif previous and cursor[0] != previous[0]:
            # Epoch IDs are opaque. Keep a bounded history on this socket so
            # delayed snapshots or changes cannot undo a recent transition.
            book._feed_retired_epochs = (previous[0], *book._feed_retired_epochs[:3])
        book._feed_cursor = cursor

    def _invalidate(self, runtime, tid, reason, ts, floor=None):
        self.counts[reason] += 1
        # While awaiting a book, the cursor is the highest observed sequence,
        # including the change that exposed the gap. No delta is applied.
        book = runtime.books[tid]
        if floor:
            self._set_cursor(book, floor)
        self.begin_resync(runtime, [tid], ts)

    @staticmethod
    def begin_resync(runtime, ids, ts=0):
        """Invalidate all copies together, retaining this socket's sequence floors."""
        cursors = {
            tid: (runtime.books[tid]._feed_cursor, runtime.books[tid]._feed_retired_epochs)
            for tid in ids
        }
        runtime.disconnect(ids)
        for tid, (cursor, retired) in cursors.items():
            book = runtime.books[tid]
            book._feed_cursor, book._feed_retired_epochs = cursor, retired
            book._feed_resync = True
            book._feed_recovery_at = max(book.timestamp, ts)
            # A recovery can finish and a second gap open inside a single frame.
            # A completed write for the first gap must never authorize the second.
            book._feed_pending_request = object()

    @staticmethod
    def pending_requests(runtime, ids):
        return {
            tid: request
            for tid in ids
            if (request := runtime.books[tid]._feed_pending_request) is not None
        }

    @staticmethod
    def resync_sent(runtime, ids):
        """Allow a fresh unsequenced baseline after the subscription write."""
        for tid in ids:
            book = runtime.books.get(tid)
            if book is not None and book._feed_resync:
                book._feed_pending_request = None

    def snapshot(self, runtime, tid, msg, ts):
        book = runtime.books[tid]
        cursor = self._cursor(msg, snapshot=True)
        if cursor is False:
            if not book._feed_resync:
                self._invalidate(runtime, tid, "invalidSequence", ts)
                return {tid}
            return None
        previous = book._feed_cursor
        if cursor is None or previous is None:
            # Without two cursors, only a post-subscription book that meets
            # the observed time floor can prove freshness during recovery.
            stale = (
                book._feed_resync
                and (book._feed_pending_request is not None or ts < book._feed_recovery_at)
            ) or (book.ready and (previous is not None or ts < book.timestamp))
        else:
            # An equal sequence can fill a missing baseline, but it cannot
            # prove that an older snapshot supersedes an already healthy book.
            stale = (
                cursor[0] in book._feed_retired_epochs
                or (previous[0] == cursor[0] and cursor[1] < previous[1])
                or (book.ready and cursor == previous and ts < book.timestamp)
            )
        if stale:
            self.counts["staleBooks"] += 1
            return None
        if cursor:
            self.counts["sequencedBooks"] += 1
        if book._feed_resync:
            self.counts["recoveredBooks"] += 1
            book._feed_pending_request = None
            book._feed_recovery_at = 0
        self._set_cursor(book, cursor)
        book._feed_resync = False
        # NEX orders by sequence. Keep the local timestamp monotone across
        # publisher clock skew, without weakening the pre-NEX timestamp gate.
        if book.ready and cursor and ts < book.timestamp:
            return msg | {"timestamp": book.timestamp // 1_000_000}
        return msg

    def changes(self, runtime, allowed, msg, ts):
        """Preflight the entire frame. Never publish a prefix for a gapped asset."""
        changes = msg.get("price_changes", [])
        kept = None
        resync = None
        for i, change in enumerate(changes):
            tid = change.get("asset_id")
            if tid not in allowed or msg.get("market") != runtime.tokens[tid].condition_id:
                if kept is not None:
                    kept.append(change)
                continue
            book = runtime.books.get(tid)
            reason = None
            if book is not None and (book.ready or book._feed_resync):
                new = self._cursor(change)
                old = book._feed_cursor
                if new and new[0] in book._feed_retired_epochs:
                    self.counts["retiredDeltas"] += 1
                elif book._feed_resync:
                    if new is None and change.get("side") in ("BUY", "SELL"):
                        book._feed_recovery_at = max(book._feed_recovery_at, ts)
                    elif (
                        new
                        and change.get("side") in ("BUY", "SELL")
                        and (old is None or new[0] != old[0] or new[1] > old[1])
                    ):
                        self._set_cursor(book, new)
                        book._feed_recovery_at = max(book._feed_recovery_at, ts)
                        self.counts["resyncFloorAdvances"] += 1
                elif new is False or (new and change.get("side") not in ("BUY", "SELL")):
                    reason = "invalidSequence"
                elif old and not new:
                    reason = "unsequencedDeltas"
                elif old and new[0] != old[0]:
                    reason = "epochChanges"
                elif old and new[1] > old[1] + 1:
                    reason = "sequenceGaps"
                elif old and new[1] <= old[1]:
                    self.counts["duplicateDeltas"] += 1
                else:
                    if new:
                        book._feed_cursor = new
                        self.counts["sequencedDeltas"] += 1
                    if kept is not None:
                        kept.append(change)
                    continue
            if kept is None:
                kept = list(changes[:i])
            if reason:
                floor = new if reason in ("sequenceGaps", "epochChanges") else None
                self._invalidate(runtime, tid, reason, ts, floor)
                if resync is None:
                    resync = set()
                resync.add(tid)
        if kept is None:
            return msg, None
        if resync:
            kept = [row for row in kept if row.get("asset_id") not in resync]
        # Even an empty batch drives the original per-frame maintenance pass
        # (e.g. orders already waiting on another asset). Never skip that drain.
        return msg | {"price_changes": kept}, resync
