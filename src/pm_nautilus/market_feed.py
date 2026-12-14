"""Public order book continuity and bounded lifecycle hints, independent of orders.

https://docs.polymarket.com/nex/market-feed-sequencing
The publisher mirrors sequence numbers across outcomes; subscriptions and
snapshots are per asset. Only the socket owner filters frames, before fanout.
"""

from collections import Counter
from time import monotonic


class MarketFeed:
    def __init__(self):
        self.counts = Counter()
        self.pending_since = None
        self.next_hint_scan = 0
        self.next_resolution = 0

    def diagnostics(self, groups):
        result = {"groups": groups, "groupCount": len(groups)}
        if self.counts:
            result["feed"] = dict(self.counts)
        return result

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

    def _invalidate(self, runtime, tid, reason):
        self.counts[reason] += 1
        # A local resubscription still rejects lower books in this epoch.
        # A real transport disconnect separately clears all cursor state.
        previous = runtime.books[tid]._feed_cursor
        runtime.disconnect([tid])  # invalidates all account copies before any evaluation
        runtime.books[tid]._feed_cursor = previous
        runtime.books[tid]._feed_resync = True

    def snapshot(self, runtime, tid, msg, ts):
        book = runtime.books[tid]
        cursor = self._cursor(msg, snapshot=True)
        if cursor is False:
            if not book._feed_resync:
                self._invalidate(runtime, tid, "invalidSequence")
                return {tid}
            return None
        previous = book._feed_cursor
        if previous and cursor and previous[0] == cursor[0] and cursor[1] < previous[1]:
            self.counts["staleBooks"] += 1
            return None
        if cursor:
            self.counts["sequencedBooks"] += 1
        if book._feed_resync:
            self.counts["recoveredBooks"] += 1
        book._feed_cursor = cursor
        book._feed_resync = False
        # NEX orders by sequence. Keep the local timestamp monotone across
        # publisher clock skew, without weakening the pre-NEX timestamp gate.
        if book.ready and (cursor or previous) and ts < book.timestamp:
            return msg | {"timestamp": book.timestamp // 1_000_000}
        return msg

    def changes(self, runtime, allowed, msg):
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
            if book is not None and book.ready:
                new = self._cursor(change)
                old = book._feed_cursor
                if new is False or (new and change.get("side") not in ("BUY", "SELL")):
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
                kept = changes[:i]
            if reason:
                self._invalidate(runtime, tid, reason)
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
