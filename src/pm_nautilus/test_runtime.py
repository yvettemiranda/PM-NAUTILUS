"""TEST-only scheduling: defer unowned previews while preserving every quote."""

from sqlite3 import Connection

from . import strategy
from .store import Store
from .strategy import Runtime, TokenRegistry
from .test_construction import close_test_runtime, construct_test_runtime


class TestTokenRegistry(TokenRegistry):
    """The original metadata index plus a TEST-only mutation version for caches."""

    __test__ = False

    def __init__(self, *args, **kwargs):
        self.test_version = 0
        super().__init__(*args, **kwargs)

    def __setitem__(self, key, token):
        changed = key not in self or self[key] != token
        super().__setitem__(key, token)
        if changed:
            self.test_version += 1

    def __delitem__(self, key):
        super().__delitem__(key)
        self.test_version += 1

    def clear(self):
        changed = bool(self)
        super().clear()
        if changed:
            self.test_version += 1


class TestRuntime(Runtime):
    __test__ = False

    def __init__(self, path, mode="TEST", clock=None, live_factory=None, storage_guard=None):
        if mode != "TEST":
            raise ValueError("TestRuntime仅适用于TEST模式")
        self._static_rejections = None
        self.test_market_epoch = 0
        self._paused_dirty_capture = None
        self._test_can_defer = True
        self._test_preview_pending = set()
        self._test_empty_paused_proof = None
        self._native_deferred = set()
        self._native_replaying = False
        super().__init__(path, mode, clock, live_factory, storage_guard)
        self.tokens = TestTokenRegistry(self.tokens)
        self.native.bus.subscribe("data.book.deltas.*", self._mark_test_preview_quote)

    def _mark_test_preview_quote(self, deltas):
        token_id = self.instrument_tokens.get(str(deltas.instrument_id))
        token = self.tokens.get(token_id)
        if token is not None:
            self._test_preview_pending.add(self.cycle_id(token))

    # When False (production), a PAUSED account monitors only markets it still
    # owns work in; see _eligibility_candidates. Tests of unrelated shared-feed
    # mechanisms may set True to keep the earlier full PAUSED feed.
    paused_full_feed = False

    def _eligibility_candidates(self):
        """A PAUSED TEST account takes no market data it cannot act on.

        PAUSED opens nothing new, so only markets with owned work stay
        monitored: open cycles (target sells, stop-loss) and active orders.
        Every other market would cost the shared feed, this account's quote
        handling and its 5 s eligibility pass. START restores the full set
        before any buy can be planned (refresh_eligibility in _finish_start).
        """
        if self.paused_full_feed:
            return super()._eligibility_candidates()
        try:
            paused = self.status == "PAUSED"
        except Exception:
            paused = False  # Unreadable status: keep the original complete set.
        if not paused:
            return super()._eligibility_candidates()
        owned = {cycle["token_id"] for cycle in self.business["cycles"].values()}
        owned.update(intent["token_id"] for intent in self.store.intents(active_only=True).values())
        return [(tid, self.tokens[tid]) for tid in sorted(owned) if tid in self.tokens]

    def _eligibility_rows(self, candidates, now, reasons):
        """Avoid walking the entire TEST catalog every five seconds.

        Remember only provably stable rejections for at most five minutes.
        Recheck all possible candidates in their original registry order. A
        holding, settlement, outage, order or quote never enters this cache.
        """
        tokens = self.tokens
        if (
            type(self) is not TestRuntime
            or self.mode != "TEST"
            or type(tokens) is not TestTokenRegistry
            or len(tokens) < 4096
            or type(candidates) is not type({}.items())
            or len(candidates) != len(tokens)
            or "_eligibility_candidates" in self.__dict__
        ):
            self._static_rejections = None
            yield from super()._eligibility_rows(candidates, now, reasons)
            return
        key = (
            tokens.test_version,
            self.preferences.model_dump_json(),
            frozenset(self.official_tags),
            strategy.static_reason,
        )
        cached = self._static_rejections
        if cached is not None:
            owner, signature, start, end, revisit, skipped = cached
            if owner is tokens and signature == key and start <= now < end:
                for tid in revisit:
                    token = tokens[tid]
                    yield (
                        tid,
                        token,
                        strategy.static_reason(token, self.preferences, now, self.official_tags),
                    )
                for reason, count in skipped.items():
                    reasons[reason] += count
                return
        self._static_rejections = None
        end = now + 300_000_000_000
        revisit, skipped = [], {}
        for tid, token, reason in super()._eligibility_rows(candidates, now, reasons):
            yield tid, token, reason
            if revisit is None:
                continue
            if reason is not None and _stable_rejection(reason, token, now, end):
                if reason in skipped:
                    skipped[reason] += 1
                    continue
                # Keep the first occurrence to preserve reason insertion order.
                skipped[reason] = 0
            revisit.append(tid)
            if len(revisit) > 32768:
                revisit = None  # Bound memory when most of a large catalog qualifies.
        if revisit is not None and skipped:
            self._static_rejections = tokens, key, now, end, tuple(revisit), skipped

    def defer_native_quote(self, token):
        """A PAUSED TEST account keeps every Python quote but not its Nautilus copy.

        Decisions, TEST fills and shadow depth read the Python books only; the
        Nautilus book copy is a publication path whose only subscribers mark
        work, which the caller already does. Copying every public quote into
        each paused account's Nautilus engine cost as much as all the rest of
        quote handling together. START replays a complete snapshot of every
        skipped book before the account can trade.
        """
        try:
            if self._native_replaying or self.mode != "TEST" or self.status != "PAUSED":
                return False
        except Exception:
            return False  # Unreadable status: keep the original publication path.
        self._native_deferred.add(token.token_id)
        self._test_preview_pending.add(self.cycle_id(token))
        return True

    def _replay_deferred_native(self):
        deferred, self._native_deferred = self._native_deferred, set()
        self._native_replaying = True
        try:
            for token_id in sorted(deferred):
                token = self.tokens.get(token_id)
                book = self.books.get(token_id)
                if token is not None and book is not None and book.ready:
                    # A complete snapshot (CLEAR + every level) supersedes all
                    # skipped snapshots and changes for this token.
                    self.native.feed(token, book)
        finally:
            self._native_replaying = False

    def add_tokens(self, tokens, official_tags=None):
        # Shared-feed planning may cache unchanged consumers. Metadata/tick
        # delivery invalidates that plan only after a successful commit.
        result = super().add_tokens(tokens, official_tags)
        self.test_market_epoch += 1
        return result

    def refresh_eligibility(self):
        previous = self.monitored
        result = super().refresh_eligibility()
        paused = self.status == "PAUSED"
        if paused and not self.paused_full_feed and self.dirty:
            # PAUSED keeps deferred Events dirty until START. Events this
            # account no longer monitors (and owns no work in) need no deferral:
            # START marks every then-eligible Event dirty anyway. Without this,
            # they stayed dirty forever and every public frame drained them.
            self.dirty &= set(self.events) | self._maintenance_events()
        self._test_preview_pending.update(self.dirty)
        self._test_can_defer = paused
        if previous != self.monitored:
            self.test_market_epoch += 1
        return result

    def evaluate(self, event_id, dispatch=True):
        try:
            result = super().evaluate(event_id, dispatch)
            self._test_preview_pending.discard(event_id)
            return result
        finally:
            if self._paused_dirty_capture is not None:
                # Original drain intentionally clears callback dirtiness at its
                # pass boundary. Keep new unowned previews pending for the UI,
                # including an event whose position was just fully sold.
                self._paused_dirty_capture.update(self.dirty)

    def _maintenance_events(self):
        # PAUSED keeps the original target sells, stop observations, pending
        # orders and settlement rights. Only events with no owned work may wait.
        events = set(self.business["cycles"])
        events.update(target["event_id"] for target in self.business["targets"].values())
        events.update(
            intent["event_id"] for intent in self.store.intents(active_only=True).values()
        )
        events.update(
            claim["event_id"]
            for claim in self.business["claims"].values()
            if claim["state"] != "CREDITED"
        )
        return events

    def _empty_paused_without_work(self):
        """Skip only a previously proven empty PAUSED owner with no DB changes.

        Each quote still checks foreign SQLite commits. Transaction snapshots
        cannot establish or reuse a proof: a later rollback may restore rights.
        Financial objects, cash, holdings and orders are never shared or cached.
        """
        business = self.business
        store = self.store
        if (
            self.mode != "TEST"
            or type(business) is not dict
            or any(
                type(business.get(key)) is not dict or business[key]
                for key in ("cycles", "targets", "claims")
            )
            or "recovery_error" not in business
            or business["recovery_error"] is not None
            or self._paused_dirty_capture is not None
            or type(store) is not Store
            or store._closed
            or type(store.db) is not Connection
        ):
            self._test_empty_paused_proof = None
            return False
        db = store.db
        try:
            if db.in_transaction:
                self._test_empty_paused_proof = None
                return False
            version = db.execute("PRAGMA data_version").fetchone()[0]
            stamp = (store, db, db.total_changes, version, self._start_epoch)
            proof = self._test_empty_paused_proof
            if proof is not None and proof[0] == stamp:
                return True
            self._test_empty_paused_proof = None
            if self.status != "PAUSED" or store.intents(active_only=True):
                return False
            generation = store.generation
            # A writer can commit between the separate reads above. Such an
            # uncertain observation must retain the original complete path.
            after = db.execute("PRAGMA data_version").fetchone()[0]
            if stamp != (store, db, db.total_changes, after, self._start_epoch):
                return False
            self._test_empty_paused_proof = (stamp, generation)
            return True
        except Exception:
            self._test_empty_paused_proof = None
            return False

    def drain(self):
        if self.faulted or not self._test_can_defer:
            return super().drain()
        if self._empty_paused_without_work():
            return
        if self.status != "PAUSED":
            self._test_can_defer = False
            return super().drain()
        maintenance = self.dirty & self._maintenance_events()
        if not maintenance:
            # Keep these exact events dirty. Books/native quotes and durable
            # shadow depth have already been updated by the ordinary feed path.
            return
        deferred = self.dirty - maintenance
        self.dirty = maintenance
        previous_capture = self._paused_dirty_capture
        captured = set()
        self._paused_dirty_capture = captured
        try:
            return super().drain()
        finally:
            self._paused_dirty_capture = previous_capture
            try:
                deferred.update(captured - self._maintenance_events())
            except Exception:
                # A failing ledger must not erase pending work or replace the
                # original exception merely because rights cannot be reread.
                deferred.update(captured)
            self._test_preview_pending.update(captured & deferred)
            self.dirty.update(deferred)

    def disconnect(self, token_ids):
        token_ids = tuple(token_ids)
        result = super().disconnect(token_ids)
        self._test_preview_pending.update(
            self.cycle_id(self.tokens[token_id])
            for token_id in token_ids
            if token_id in self.tokens
        )
        return result

    def pause(self):
        self._test_empty_paused_proof = None
        result = super().pause()
        self._test_can_defer = True
        return result

    def refresh_test_market_preview(self):
        """Owner-loop, read-only preview requested by the TEST market detail view."""
        if self.faulted or self.status != "PAUSED":
            return
        maintenance = self._maintenance_events()
        pending = self._test_preview_pending - maintenance
        pending.update(self._time_sensitive_events & self.events.keys() - maintenance)
        for event_id in pending:
            self.evaluate(event_id, dispatch=False)
        # Preview completion belongs only to the page. Trading dirtiness must
        # survive reads so a quote seen while PAUSED is still pending at START.

    def _finish_start(self, result):
        self._test_empty_paused_proof = None
        if result["ok"]:
            # Before RUNNING: every Nautilus book is current when trading resumes.
            self._replay_deferred_native()
            # PAUSE followed by START can happen before the next control tick,
            # leaving the old control cache at RUNNING. Every explicit START
            # must rebuild the complete current candidate ordering regardless
            # of that cache, prior page reads or deferred quotation work.
            self._refresh_control = None
        return super()._finish_start(result)

    async def start_async(self):
        # A PAUSE during even the first storage await invalidates this START.
        # The original LIVE implementation remains untouched by this TEST guard.
        epoch = self._start_epoch
        if self.storage_guard is not None:
            await self.storage_guard.refresh()
        if epoch != self._start_epoch:
            raise ValueError("启动核对期间状态已更改，请重新点击 START")
        self._check_start_readiness()
        result = await self.validate_async()
        if epoch != self._start_epoch:
            raise ValueError("启动核对期间状态已更改，请重新点击 START")
        self._check_start_readiness()
        self._finish_start(result)

    def test_market_pending_events(self):
        # Summary responses must not present an old READY preview as current.
        return self._test_preview_pending if self.status == "PAUSED" else ()

    def close(self):
        return close_test_runtime(self)


def create_runtime(path, mode="TEST", clock=None, live_factory=None, storage_guard=None):
    """Retain the app's Runtime factory seam and the original LIVE construction."""
    if mode == "TEST":
        return construct_test_runtime(TestRuntime, path, mode, clock, live_factory, storage_guard)
    return Runtime(path, mode, clock, live_factory, storage_guard)


def _stable_rejection(reason, token, now, end):
    """Conservative time bounds for rules.static_reason, never for a positive result."""
    # At game start even an expired token may report a different failure.
    if token.game_start_ns is not None and now < token.game_start_ns < end:
        return False
    if reason == "PROGRESS_BELOW_ZERO":
        return token.opened_ns >= end
    if reason == "PROGRESS_ABOVE_MAX":
        return token.ends_ns >= end
    return reason in (
        "CLOSED",
        "RESULT_COUNT",
        "CATEGORY",
        "GAME_START",
        "DURATION_MISSING",
        "DURATION_BELOW_MIN",
        "DURATION_ABOVE_MAX",
    )
