"""Conservative TEST-only reuse of an already complete public subscription plan."""

import asyncio

from .market import ORIGINAL_CONSUMER_ID_RULES, MarketService, PublicMarketHub
from .market_stream import MarketConnection
from .strategy import Runtime, TokenRegistry
from .test_runtime import TestRuntime, TestTokenRegistry
from .test_quotes import PreparedTestQuote
from .test_discovery import scan_page
from .test_metadata import reuse_public_token
from .test_public_queries import TestPublicQueries

# A periodic (5 s control loop) TEST request may reuse a full plan this recent.
# Every TEST account's loop asks independently, and one full plan already covers
# all consumers, so ten accounts produced about two complete plans a second.
PERIODIC_PLAN_SECONDS = 5

_ORIGINAL_GET = MarketService.get
_ORIGINAL_PAGE = MarketService.discovery_page
_ORIGINAL_MESSAGE = MarketService.message
_ORIGINAL_SUBSCRIPTIONS = MarketService.desired_subscription_ids


class TestMarketService(MarketService):
    """Identify redundant TEST requests without changing LIVE's entry point."""

    __test__ = False

    def start(self):
        if self.closed:
            raise ValueError("该TEST账户后台已停止，请重新启动程序后恢复")
        return super().start()

    async def start_async(self):
        if self.closed:
            raise ValueError("该TEST账户后台已停止，请重新启动程序后恢复")
        result = await super().start_async()
        if self.hub is not None and self._scan_finished_at is not None and not self.closed:
            # A PAUSED account held only owned markets. Subscribe the full
            # eligible set now rather than at the next 5 s control tick. Books
            # that are not ready yet keep their events INCOMPLETE (no buy).
            try:
                await self.sync_subscriptions()
            except Exception:
                pass  # The 5 s control loop plans again and owns error reporting.
        return result

    async def sync_subscriptions(self):
        if type(self.hub) is TestMarketHub:
            await self.hub.sync_test_subscriptions(self)
        else:
            await super().sync_subscriptions()

    async def get(self, url, **params):
        if (
            type(self.hub) is TestMarketHub
            and type(self.runtime) is TestRuntime
            and not self.closed
            and self.http is self.hub.http
        ):
            return await self.hub._test_public_queries.get(super().get, url, **params)
        return await super().get(url, **params)


def create_market_service(runtime, transport=None, hub=None, *, capture=None):
    kind = TestMarketService if type(runtime) is TestRuntime else MarketService
    return kind(runtime, transport=transport, hub=hub, capture=capture)


class TestMarketHub(PublicMarketHub):
    """Skip redundant planning only when it cannot repair or change anything.

    Sockets, heartbeat and recovery remain the original hub's implementation.
    TEST quotes reuse immutable integer decoding; LIVE consumes original raw
    messages and always executes its original subscription planning path.
    Only redundant TEST requests may reuse a completely ready mixed plan.
    """

    __test__ = False

    def __init__(self, transport=None):
        super().__init__(transport=transport)
        self._complete_test_plan = None
        self.plan_runs = 0
        self.plan_skips = 0
        self._test_sync_requester = None
        self._test_public_queries = TestPublicQueries()
        self._last_full_plan_at = None
        self.plan_debounces = 0
        self._scan_page_owner = None

    async def _scan_page(self, **params):
        # Discovery owns the lock. Direct callers (including concurrent public
        # queries) must still receive the complete, unprojected JSON tree.
        self._scan_page_owner = asyncio.current_task()
        try:
            return await self.discovery_page(**params)
        finally:
            self._scan_page_owner = None

    def _decode_event_page(self, raw):
        original = super()._decode_event_page
        if (
            type(self) is TestMarketHub
            and self._scan_page_owner is not None
            and self._scan_page_owner is asyncio.current_task()
            and getattr(self.get, "__func__", None) is _ORIGINAL_GET
            and getattr(self.discovery_page, "__func__", None) is _ORIGINAL_PAGE
            and self.services
            and all(
                type(service) is TestMarketService
                and not service.closed
                and type(service.runtime) is TestRuntime
                and service.runtime.mode == "TEST"
                for service in self.services
            )
        ):
            return scan_page(raw, original)
        return original(raw)

    def _quotes_backed_up(self, *, heartbeat=False):
        # The shared public runtime says TEST even with a LIVE consumer.
        if (
            self.closed
            or not self.services
            or any(
                type(service) is not TestMarketService or service.closed
                for service in self.services
            )
        ):
            return False
        return any(
            isinstance(ws, MarketConnection)
            and (ws.heartbeat_blocked() is True if heartbeat else ws.read_paused() is True)
            for ws in self.sockets.values()
        )

    async def _yield_to_quotes(self, budget):
        """Give the sole readers time to drain their bounded transport queues.

        Recheck every 50 ms. Spend at most one second of the sweep allowance per
        page and charge actual overshoot. No network waits or HTTP retries here.
        """
        return await self._wait_for_readers(budget, heartbeat=False)

    async def _yield_to_heartbeat(self, budget):
        """Let the reader reach a pending Pong before adding more catalog work."""
        return await self._wait_for_readers(budget, heartbeat=True)

    async def _wait_for_readers(self, budget, *, heartbeat):
        if budget <= 0 or not self._quotes_backed_up(heartbeat=heartbeat):
            return 0.0
        clock = asyncio.get_running_loop().time
        started = clock()
        spent = 0.0
        cap = min(8.0 if heartbeat else 1.0, budget)
        while spent < cap:
            delay = min(0.05, cap - spent)
            await asyncio.sleep(delay)
            spent = max(spent + delay, clock() - started)
            if not self._quotes_backed_up(heartbeat=heartbeat):
                break
        if heartbeat:
            self.feed.counts["scanHeartbeatWaits"] += 1
            self.feed.counts["scanHeartbeatMs"] += round(spent * 1000)
        else:
            self.feed.counts["scanYieldPages"] += 1
            self.feed.counts["scanYieldMs"] += round(spent * 1000)
        return spent

    def _restored_catalog(self):
        # The first sweep used to retain a second full catalog alongside
        # the one decoded at boot. Never read from LIVE or between accounts.
        if len(self.services) != 1:
            return None
        service = next(iter(self.services))
        runtime = service.runtime
        if (
            service.closed
            or type(runtime) is not TestRuntime
            or type(runtime.tokens) is not TestTokenRegistry
        ):
            return None

        def reuse(fresh):
            if service.closed or service not in self.services or len(self.services) != 1:
                return fresh
            return reuse_public_token(runtime.tokens.get(fresh.token_id), fresh)

        return reuse

    async def close(self):
        try:
            await self._test_public_queries.close()
        finally:
            await super().close()

    def consumer_subscription_ids(self, service):
        if type(service) is not TestMarketService or type(service.runtime) is not TestRuntime:
            return super().consumer_subscription_ids(service)
        try:
            ids = super().consumer_subscription_ids(service)
            if type(ids) is not set:
                raise ValueError("TEST订阅集合无效")
            return ids
        except Exception as exc:
            self.consumer_error(service, exc)
            service.closed = True
            self.services.discard(service)
            return set()

    def _prepare_subscription_consumer(self, service, ids):
        if type(service) is not TestMarketService or type(service.runtime) is not TestRuntime:
            return super()._prepare_subscription_consumer(service, ids)
        try:
            return super()._prepare_subscription_consumer(service, ids)
        except Exception as exc:
            self.consumer_error(service, exc)
            service.closed = True
            self.services.discard(service)
            return False

    def _known_quote_consumers(self):
        has_test = False
        for service in self.services:
            if type(service) not in (MarketService, TestMarketService) or service.closed:
                return False
            runtime = service.runtime
            has_test |= type(runtime) is TestRuntime
            if not (
                (
                    type(service) is TestMarketService
                    and type(runtime) is TestRuntime
                    and runtime.mode == "TEST"
                )
                or (
                    type(service) is MarketService
                    and type(runtime) is Runtime
                    and runtime.mode == "LIVE"
                )
            ):
                return False
            if (
                getattr(service.message, "__func__", None) is not _ORIGINAL_MESSAGE
                or getattr(service.desired_subscription_ids, "__func__", None)
                is not _ORIGINAL_SUBSCRIPTIONS
            ):
                return False
        return has_test

    def message(self, msg, allowed):
        if self.closed:
            return
        if not self._known_quote_consumers():
            return super().message(msg, allowed)
        if PreparedTestQuote.supports(msg):
            return super().message(msg, allowed, _prepared=PreparedTestQuote(msg))
        if (
            type(msg) is dict
            and type(kind := msg.get("event_type")) is str
            and kind in ("best_bid_ask", "last_trade_price")
            and type(msg.get("timestamp", 0)) in (str, int)
            and self._passive_test_frame(allowed)
        ):
            # These notifications have no book, capture or drain action, even
            # with pending candidates. Retain the hub's timestamp validation
            # before skipping the per-account intersection of up to 200 IDs.
            int(msg.get("timestamp", 0))
            return
        return super().message(msg, allowed)

    def _passive_test_frame(self, allowed):
        # _known_quote_consumers already checked the service methods. Custom
        # hooks, mixed LIVE subscriptions and unusual containers keep fanout
        # and the original per-consumer error handling.
        return (
            type(self) is TestMarketHub
            and type(allowed) is set
            and type(self.services) is set
            and type(self.unsupported_ticks) is dict
            and getattr(self._deliver_message, "__func__", None) is _ORIGINAL_DELIVERY
            and getattr(self._consumer_allowed, "__func__", None) is _ORIGINAL_ALLOWED
            and self._idle_delivery is _ORIGINAL_IDLE
            and type(self).consumer_subscription_ids in ORIGINAL_CONSUMER_ID_RULES
            and all(
                type(service) is TestMarketService
                and type(getattr(service.runtime, "monitored", None)) is set
                and type(getattr(service.runtime, "market_availability", None)) is dict
                and type(getattr(service, "unsupported_ticks", None)) is dict
                and type(getattr(service.runtime, "dirty", None)) is set
                and type(getattr(service.runtime, "_candidate_backlog", None)) is set
                for service in self.services
            )
        )

    def _deliver_message(self, service, msg, allowed, _prepared):
        if _prepared is not None and type(service) is TestMarketService:
            touched = {
                token_id
                for token_id in _prepared.touched
                if token_id in allowed and token_id in service.runtime.monitored
            }
            if not touched and self._idle_delivery(service):
                return
            service.message(msg, touched, _prepared=_prepared)
        elif type(service) is TestMarketService and type(service.runtime) is TestRuntime:
            ids = self._consumer_allowed(service, allowed)
            if not ids and self._idle_delivery(service):
                return
            service.message(msg, ids)
        else:
            super()._deliver_message(service, msg, allowed, _prepared)

    @staticmethod
    def _idle_delivery(service):
        """A frame with none of this TEST account's tokens and no pending work.

        The original call would update no book and drain an empty work set
        (no evaluation, no order); skipping it changes nothing. Any pending
        dirty Event or waiting candidate batch keeps the original call.
        """
        runtime = service.runtime
        return (
            type(runtime) is TestRuntime
            and getattr(service.message, "__func__", None) is MarketService.message
            and not runtime.dirty
            and not runtime._candidate_backlog
        )

    async def sync_test_subscriptions(self, requester):
        # Same lock as the original entry point. Never leak a TEST request's
        # permission to skip into a concurrent LIVE/control/recovery request.
        async with self.subscription_lock:
            eligible = (
                type(requester) is TestMarketService
                and requester.hub is self
                and requester in self.services
                and not requester.closed
            )
            if (
                eligible
                and getattr(requester, "_periodic_sync", False)
                and self._recent_plan_covers(requester)
            ):
                self.plan_debounces += 1
                return
            self._test_sync_requester = requester if eligible else None
            try:
                await self._sync_subscriptions()
            finally:
                self._test_sync_requester = None

    def _recent_plan_covers(self, requester):
        """A periodic TEST request has nothing a recent full plan did not cover.

        Anything the requester itself changed, a pending recovery, new discovery
        metadata, a ready shared book it has not received yet, or any LIVE
        consumer always runs the original planning path. Otherwise the next full
        plan (at most PERIODIC_PLAN_SECONDS away) serves every consumer.
        """
        try:
            if self._last_full_plan_at is None or self.closed:
                return False
            if self._loop_time() - self._last_full_plan_at >= PERIODIC_PLAN_SECONDS:
                return False
            runtime = requester.runtime
            if (
                type(requester) is not TestMarketService
                or type(runtime) is not TestRuntime
                or runtime.mode != "TEST"
                or runtime.faulted
                or runtime.market_recovering
                or self._has_recovery(self)
                or self._has_recovery(requester)
                or any(
                    type(service) not in (MarketService, TestMarketService)
                    or service.runtime.mode != "TEST"
                    for service in self.services
                )
                or (
                    self.discovery_version
                    and self.consumer_versions.get(requester) != self.discovery_version
                )
            ):
                return False
            ids = requester.desired_subscription_ids()
            if self._subscription_monitored.get(requester) != ids:
                return False
            assigned = set().union(*self.active_groups.values()) if self.active_groups else set()
            if not ids <= assigned:
                return False
            source_books, books = self.runtime.books, runtime.books
            for tid in ids:
                source = source_books.get(tid)
                if source is not None and source.ready:
                    own = books.get(tid)
                    if own is None or not own.ready:
                        return False
            return True
        except Exception:
            return False

    @staticmethod
    def _has_recovery(owner):
        return any(
            getattr(owner, name)
            for name in (
                "_availability_fresh_pending",
                "_availability_subscribe_pending",
                "_availability_fresh_requested_at",
                "_availability_timestamp_floor",
                "_subscription_retries",
            )
        )

    def _complete_signature(self):
        """Owner-loop snapshot, never a substitute for quote/book validation."""
        if self.closed or not self.services or not self.active_groups:
            return None
        try:
            services = tuple(sorted(self.services, key=id))
            # Check every consumer, including a closing LIVE owner. Unknown
            # runtimes/services must use the complete original planning path.
            if any(
                type(service) not in (MarketService, TestMarketService)
                or service.closed
                or not (
                    (type(service.runtime) is TestRuntime and service.runtime.mode == "TEST")
                    or (type(service.runtime) is Runtime and service.runtime.mode == "LIVE")
                )
                for service in services
            ):
                return None
            if (
                self._scan_tick_versions is not None
                or self.scan_status.get("scanning")
                or self.scan_status.get("streamError")
                or self.scan_status.get("serviceError")
                or self.scan_status.get("lastError")
                or self.scan_status.get("storageDeferred")
                or self._has_recovery(self)
                or set(self.active_groups) != set(self.tasks)
                or set(self.active_groups) != set(self.streams)
                or set(self.active_groups) != set(self.sockets)
            ):
                return None
            assigned = set()
            groups = []
            for group, ids in self.active_groups.items():
                entry, task, socket = self.streams[group], self.tasks[group], self.sockets[group]
                if (
                    not ids
                    or entry.get("state") != "READY"
                    or entry.get("error")
                    or task.done()
                    or any(
                        (book := self.runtime.books.get(tid)) is None or not book.ready
                        for tid in ids
                    )
                ):
                    return None
                assigned.update(ids)
                groups.append((group, frozenset(ids), task, socket))
            consumers = []
            desired = set()
            for service in services:
                runtime = service.runtime
                if type(runtime) is TestRuntime:
                    if (
                        type(runtime.tokens) is not TestTokenRegistry
                        or type(runtime.test_market_epoch) is not int
                        or type(runtime.tokens.test_version) is not int
                    ):
                        return None
                    metadata = (runtime.test_market_epoch, runtime.tokens.test_version)
                else:
                    if type(runtime.tokens) is not TokenRegistry:
                        return None
                    # Original LIVE has no TEST version counters. Tokens are
                    # immutable; retain their complete contents so same-ID
                    # tick/metadata replacements cannot hit an old signature.
                    metadata = tuple(runtime.tokens.items())
                if (
                    runtime.store._closed
                    or runtime.faulted
                    or not runtime.storage_can_open
                    or service.scan_status.get("scanning")
                    or service.scan_status.get("streamError")
                    or service.scan_status.get("serviceError")
                    or service.scan_status.get("lastError")
                    or service.scan_status.get("storageDeferred")
                    or runtime.market_recovering
                    or self._has_recovery(service)
                    or (
                        self.discovery_version
                        and self.consumer_versions.get(service) != self.discovery_version
                    )
                ):
                    return None
                ids = frozenset(service.desired_subscription_ids())
                if self._subscription_monitored.get(service) != ids:
                    return None
                if any((book := runtime.books.get(tid)) is None or not book.ready for tid in ids):
                    return None
                desired.update(ids)
                consumers.append(
                    (
                        service,
                        runtime,
                        runtime.tokens,
                        runtime.store.generation,
                        metadata,
                        runtime._start_epoch,
                        runtime.status,
                        runtime.preferences.model_dump_json(),
                        frozenset(runtime.monitored),
                        frozenset(runtime.market_availability),
                        frozenset(service.unsupported_ticks.items()),
                        ids,
                    )
                )
            if assigned != desired or set(self._subscription_monitored) != set(services):
                return None
            return (
                self.discovery_version,
                tuple(sorted(self._tick_versions.items())),
                len(self.runtime.tokens),
                tuple(groups),
                tuple(consumers),
            )
        except Exception:
            # A new/mocked runtime or an unfamiliar transitional state must use
            # the old path, where its ordinary validation/error handling applies.
            return None

    async def _sync_subscriptions(self):
        if not any(
            type(service.runtime) is TestRuntime and not service.closed for service in self.services
        ):
            # Once the application transfers ownership to LIVE, no TEST cache
            # or whole-TEST signature needs to be consulted at all.
            self._complete_test_plan = None
            self.plan_runs += 1
            await super()._sync_subscriptions()
            self._last_full_plan_at = self._loop_time()
            return
        signature = self._complete_signature()
        test_request = self._test_sync_requester is not None
        mixed = any(service.runtime.mode == "LIVE" for service in self.services)
        if (
            (test_request or not mixed)
            and signature is not None
            and signature == self._complete_test_plan
        ):
            self.plan_skips += 1
            # The previous complete plan is proven current: as good as a new one.
            self._last_full_plan_at = self._loop_time()
            return
        self._complete_test_plan = None
        self.plan_runs += 1
        await super()._sync_subscriptions()
        self._last_full_plan_at = self._loop_time()
        self._complete_test_plan = self._complete_signature()

    @staticmethod
    def _loop_time():
        return asyncio.get_running_loop().time()


# Only adds error isolation around the original rule.
ORIGINAL_CONSUMER_ID_RULES.add(TestMarketHub.consumer_subscription_ids)

_ORIGINAL_DELIVERY = TestMarketHub._deliver_message
_ORIGINAL_ALLOWED = TestMarketHub._consumer_allowed
_ORIGINAL_IDLE = TestMarketHub._idle_delivery
