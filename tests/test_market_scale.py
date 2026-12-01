"""Large-market scaling: cheaper paths must act exactly like the originals.

Measured locally (2026-11-11, synthetic 12,000 tokens, ten TEST accounts, one
RUNNING, 200 public changes per second on two cores): before these changes the
event loop saturated, lagged by seconds and never had every book ready; after
them every book was ready in about 20 seconds at roughly a third of one core.
"""

import asyncio
from random import Random
from types import SimpleNamespace

import pytest

from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.enums import BookAction, BookType

from pm_nautilus.books import Book
from pm_nautilus.market import MarketService, PublicMarketHub
from pm_nautilus.native import instrument_id
from pm_nautilus.test_market import TestMarketService
from pm_nautilus.test_runtime import TestRuntime
from pm_nautilus.views import dashboard

from test_market_efficiency import native_levels, public_book
from test_runtime import setup
from test_test_market_efficiency import complete_hub


def test_consumer_allowed_matches_original_full_intersection(tmp_path):
    rng = Random(3)
    hub = PublicMarketHub()
    try:
        for trial in range(200):
            monitored = {str(n) for n in range(300) if rng.random() < 0.6}
            unavailable = {str(n): {} for n in range(300) if rng.random() < 0.1}
            runtime = SimpleNamespace(monitored=monitored, market_availability=unavailable)
            service = MarketService.__new__(MarketService)
            service.runtime = runtime
            service.unsupported_ticks = {str(n): 2_500 for n in range(300) if rng.random() < 0.1}
            allowed = {str(n) for n in range(300) if rng.random() < 0.5}
            expected = allowed & hub.consumer_subscription_ids(service)
            assert hub._consumer_allowed(service, allowed) == expected
    finally:
        asyncio.run(hub.close())


def test_consumer_allowed_keeps_original_rule_for_custom_subscriptions():
    hub = PublicMarketHub()
    service = SimpleNamespace(
        runtime=SimpleNamespace(monitored={"1", "2"}, market_availability={}),
        desired_subscription_ids=lambda: {"2", "3"},
    )
    try:
        assert hub._consumer_allowed(service, {"1", "2", "3"}) == {"2", "3"}
    finally:
        asyncio.run(hub.close())


def test_stream_errors_build_each_consumer_set_once_and_match_original():
    hub = PublicMarketHub()
    calls = []

    class Consumer:
        closed = False

        def __init__(self, ids):
            self.ids = ids
            self.scan_status = {}
            self.runtime = SimpleNamespace(store=SimpleNamespace(put=lambda *a: None))

    a, b = Consumer({"1", "2"}), Consumer({"9"})
    hub.services.update({a, b})
    hub.consumer_subscription_ids = lambda service: calls.append(service) or service.ids
    for n in range(20):
        group = (f"g{n}",)
        hub.active_groups[group] = {str(n)}
        hub.streams[group] = {"state": "READY", "error": "E%d" % n if n in (1, 2, 9) else None}
    try:
        hub.update_consumer_stream_errors()
        assert sorted(map(id, calls)) == sorted(map(id, (a, b)))
        assert a.scan_status["streamError"] == "E2" and b.scan_status["streamError"] == "E9"
        calls.clear()
        for entry in hub.streams.values():
            entry["error"] = None
        hub.update_consumer_stream_errors()
        assert calls == []  # No error anywhere: no subscription set is built.
        assert a.scan_status["streamError"] is None and b.scan_status["streamError"] is None
    finally:
        asyncio.run(hub.close())


@pytest.mark.parametrize("shared", [False, True])
def test_stream_diagnostics_do_not_load_cold_test_books(tmp_path, shared):
    async def run():
        runtime, _, token = setup(tmp_path)
        hub = PublicMarketHub() if shared else None
        service = MarketService(runtime, hub=hub)
        owner = hub or service
        missing_group, ready_group = ("missing",), ("ready",)
        cold = Book()
        cold.snapshot([(15_000, 10_000_000)], [(20_000, 10_000_000)], 1_000_000)
        cold.ask.consume(20_000, 3_000_000)
        runtime.store.save_book(token.token_id, cold)
        runtime.monitored.add("2")
        runtime.books["2"] = Book(ready=True)
        owner.active_groups = {missing_group: {token.token_id}, ready_group: {"2"}}
        owner.streams = {
            missing_group: {"state": "AWAITING_BOOKS"},
            ready_group: {"state": "READY"},
        }
        subscription_calls = []
        try:
            if hub is not None:
                original_ids = hub.consumer_subscription_ids

                def subscription_ids(consumer):
                    subscription_calls.append(consumer)
                    return original_ids(consumer)

                hub.consumer_subscription_ids = subscription_ids
                assert hub._prepare_subscription_consumer(service, {token.token_id})
                assert token.token_id not in runtime.books

            assert service.stream_diagnostics() == {
                "groups": [
                    {
                        "state": "AWAITING_BOOKS",
                        "tokenCount": 1,
                        "readyBookCount": 0,
                        "missingTokenIds": [token.token_id],
                        "taskRunning": False,
                    },
                    {
                        "state": "READY",
                        "tokenCount": 1,
                        "readyBookCount": 1,
                        "missingTokenIds": [],
                        "taskRunning": False,
                    },
                ],
                "groupCount": 2,
            }
            if hub is not None:
                assert subscription_calls == [service]
            assert token.token_id not in runtime.books

            view = dashboard(runtime, service, limit=1)["marketScan"]
            assert view["events"][0]["missingBookTokenIds"] == [token.token_id]
            assert view["events"][0]["representative"]["executableBuyPrice"] is None
            assert token.token_id not in runtime.books

            service.message(public_book(token, timestamp=2, quantity="10"), {token.token_id})
            assert runtime.books[token.token_id].ask.consumed == {20_000: 3_000_000}
            assert service.stream_diagnostics()["groups"][0]["readyBookCount"] == 1
        finally:
            if hub is not None:
                await hub.close()
            await service.close()
            runtime.close()

    asyncio.run(run())


def test_ready_stream_is_not_republished_on_every_frame():
    hub = PublicMarketHub()
    published = []
    hub.update_consumer_stream_errors = lambda: published.append(True)
    group = ("g",)
    hub.active_groups[group] = {"1"}
    hub.streams[group] = {"state": "AWAITING_BOOKS", "error": "old"}
    try:
        hub.runtime.books["1"].snapshot([(10_000, 1)], [(20_000, 1)], 1)
        hub.refresh_stream_readiness(group)
        assert hub.streams[group]["state"] == "READY" and published == [True]
        for _ in range(5):
            hub.refresh_stream_readiness(group)
        assert published == [True]
    finally:
        asyncio.run(hub.close())


def periodic(service):
    service._periodic_sync = True

    async def run():
        try:
            await service.sync_subscriptions()
        finally:
            service._periodic_sync = False

    return run()


@pytest.mark.usefixtures("paused_full_feed")
def test_periodic_requests_reuse_a_recent_plan_but_changes_plan_immediately(tmp_path, monkeypatch):
    async def run():
        async with complete_hub(tmp_path, monkeypatch, count=3, service_type=TestMarketService) as (
            hub,
            runtimes,
            services,
            sockets,
            token,
            clock,
        ):
            # Make the signature path unavailable so only the time rule can skip.
            monkeypatch.setattr(hub, "_complete_signature", lambda: None)
            await services[0].sync_subscriptions()  # Non-periodic: always plans.
            runs = hub.plan_runs
            for service in services:
                await periodic(service)
            assert hub.plan_runs == runs and hub.plan_debounces == 3
            # The requester's own subscription changed: plan at once.
            runtimes[1].update_preferences({"marketTypes": ["MULTI"]})
            await periodic(services[1])
            assert hub.plan_runs == runs + 1
            # A ready shared book the requester has not received: plan at once.
            runtimes[1].update_preferences({"marketTypes": ["BINARY", "TERNARY"]})
            await services[1].sync_subscriptions()
            runs = hub.plan_runs
            runtimes[2].disconnect([token.token_id])
            assert hub.runtime.books[token.token_id].ready
            await periodic(services[2])
            assert hub.plan_runs == runs + 1 and runtimes[2].books[token.token_id].ready
            # The window expires: the next periodic request plans again.
            runs = hub.plan_runs
            hub._last_full_plan_at -= 5
            await periodic(services[0])
            assert hub.plan_runs == runs + 1

    asyncio.run(run())


@pytest.mark.usefixtures("paused_full_feed")
def test_live_consumer_always_uses_the_original_planning_path(tmp_path, monkeypatch):
    async def run():
        async with complete_hub(tmp_path, monkeypatch, count=2, service_type=TestMarketService) as (
            hub,
            runtimes,
            services,
            sockets,
            token,
            clock,
        ):
            monkeypatch.setattr(hub, "_complete_signature", lambda: None)
            await services[0].sync_subscriptions()

            class Live:
                runtime = SimpleNamespace(mode="LIVE")
                closed = False

            live = Live()
            assert hub._recent_plan_covers(services[1])
            hub.services.add(live)
            try:
                assert not hub._recent_plan_covers(services[1])
            finally:
                hub.services.discard(live)

    asyncio.run(run())


def applied(deltas_list, token):
    book = OrderBook(instrument_id(token), BookType.L2_MBP)
    for deltas in deltas_list:
        book.apply_deltas(deltas)
    return book


def test_paused_test_account_defers_native_copy_and_start_replays_it(tmp_path):
    reference, clock, token = setup(tmp_path / "reference")
    reference.close()
    r = TestRuntime(tmp_path / "paused.sqlite", clock=clock)
    other = TestRuntime(tmp_path / "running.sqlite", clock=clock)
    received, published = [], []
    try:
        other.native.bus.subscribe("data.book.deltas.*", published.append)
        for runtime in (r, other):
            runtime.add_tokens([token])
            runtime.update_preferences({"maxBuyPriceCents": "1"})  # Quotes never buy.
        other.start()
        service, peer = MarketService(r), MarketService(other)
        r.native.bus.subscribe("data.book.deltas.*", received.append)
        assert r.status == "PAUSED"
        rng = Random(5)
        for runtime in (r, other):
            runtime.book(token.token_id, [(15_000, 10_000_000)], [(20_000, 20_000_000)], 1000)
        for n in range(60):
            side = rng.choice(("BUY", "SELL"))
            price = (
                rng.choice(("0.012", "0.015", "0.018"))
                if side == "BUY"
                else rng.choice(("0.02", "0.024", "0.03"))
            )
            msg = dict(
                event_type="price_change",
                timestamp=str(2000 + n),
                market=token.condition_id,
                price_changes=[
                    dict(
                        asset_id=token.token_id,
                        side=side,
                        price=price,
                        size=str(rng.randrange(0, 50)),
                    )
                ],
            )
            service.message(msg, {token.token_id})
            peer.message(msg, {token.token_id})
        assert received == [] and token.token_id in r._native_deferred
        assert r.cycle_id(token) in r._test_preview_pending
        # The Python book, which every decision reads, never skipped anything.
        assert dict(r.books[token.token_id].bid.external) == dict(
            other.books[token.token_id].bid.external
        )
        assert dict(r.books[token.token_id].ask.external) == dict(
            other.books[token.token_id].ask.external
        )
        r.start()
        assert len(received) == 1 and not r._native_deferred
        # The one replayed snapshot equals every change the running peer published.
        replayed = applied(received, token)
        expected = applied(published, token)
        assert len(published) > 2
        assert native_levels(replayed, "bids") == native_levels(expected, "bids")
        assert native_levels(replayed, "asks") == native_levels(expected, "asks")
        # RUNNING publishes every change again.
        msg = dict(
            event_type="price_change",
            timestamp="9000",
            market=token.condition_id,
            price_changes=[dict(asset_id=token.token_id, side="BUY", price="0.016", size="3")],
        )
        service.message(msg, {token.token_id})
        assert len(received) == 2
        asyncio.run(service.close())
        asyncio.run(peer.close())
    finally:
        r.close()
        other.close()


def test_live_runtime_never_defers_native_quotes(tmp_path):
    r, _, token = setup(tmp_path)
    try:
        assert r.status == "PAUSED" and r.defer_native_quote(token) is False
        received = []
        r.native.bus.subscribe("data.book.deltas.*", received.append)
        r.book(token.token_id, [(15_000, 1_000_000)], [(20_000, 1_000_000)], 1000)
        assert len(received) == 1
    finally:
        r.close()


def test_hub_book_snapshot_reaches_paused_python_book_without_native_copy(tmp_path):
    reference, clock, token = setup(tmp_path / "reference")
    reference.close()
    r = TestRuntime(tmp_path / "t.sqlite", clock=clock)
    try:
        r.add_tokens([token])
        received = []
        r.native.bus.subscribe("data.book.deltas.*", received.append)
        MarketService(r).message(public_book(token), {token.token_id})
        assert r.books[token.token_id].ready and received == []
    finally:
        r.close()


def run_pause_start_quotes(path, seed, defer, monkeypatch):
    from test_hot_path_efficiency import drain_variant, runtime, state, tokens

    with monkeypatch.context() as patch:
        if not defer:
            patch.setattr(TestRuntime, "defer_native_quote", lambda self, token: False)
        with drain_variant(False):
            r, clock = runtime(path, TestRuntime)
            rng = Random(seed)
            ids = [t.token_id for t in tokens()]
            states = []
            try:
                now = clock.timestamp_ns()
                for step in range(400):
                    if step in (0, 200):
                        r.start()
                    elif step in (120, 320):
                        r.pause()
                    tid = rng.choice(ids)
                    ask = rng.randrange(10, 70) * 1000
                    bid = rng.randrange(max(1, ask // 2000), ask // 1000) * 1000
                    r.book(
                        tid,
                        [(bid, rng.randrange(1, 200) * 1_000_000)],
                        [(ask, rng.randrange(1, 200) * 1_000_000)],
                    )
                    if rng.random() < 0.3:
                        now += rng.randrange(1, 40) * 1_000_000_000
                        clock.set_time(now)
                    if step % 25 == 24:
                        r.refresh_eligibility()
                        r.drain()
                    states.append(state(r))
                return states
            finally:
                r.close()


def test_native_deferral_never_changes_a_test_decision(tmp_path, monkeypatch):
    for seed in range(4):
        deferred = run_pause_start_quotes(
            tmp_path / f"d{seed}" / "s.sqlite", seed, True, monkeypatch
        )
        original = run_pause_start_quotes(
            tmp_path / f"o{seed}" / "s.sqlite", seed, False, monkeypatch
        )
        for step, (a, b) in enumerate(zip(deferred, original, strict=True)):
            assert a == b, (seed, step)
        assert deferred[-1][0]  # The scenario traded.


def published_levels(received, token):
    book = applied(received, token)
    return native_levels(book, "bids"), native_levels(book, "asks")


def python_levels(book):
    return (
        sorted(book.bid.external.items(), reverse=True),
        sorted(book.ask.external.items()),
    )


def test_continuous_snapshots_publish_only_changed_levels_with_identical_book(tmp_path):
    reference, clock, token = setup(tmp_path / "reference")
    reference.close()
    r = TestRuntime(tmp_path / "t.sqlite", clock=clock)
    received = []
    try:
        r.add_tokens([token])
        r.update_preferences({"maxBuyPriceCents": "1"})
        r.start()
        service = MarketService(r)
        r.native.bus.subscribe("data.book.deltas.*", received.append)
        rng = Random(11)
        ts = 1000

        def levels(lo, hi):
            return [
                (p * 1000, rng.randrange(1, 40) * 1_000_000)
                for p in sorted(rng.sample(range(lo, hi), rng.randrange(0, 6)))
            ]

        snapshot_kinds = []
        for step in range(300):
            ts += 1
            roll = rng.random()
            if roll < 0.35:
                before = len(received)
                r.book(token.token_id, levels(2, 20), levels(21, 40), ts)
                if len(received) > before:
                    snapshot_kinds.append(
                        any(d.action == BookAction.CLEAR for d in received[-1].deltas)
                    )
            elif roll < 0.45:
                r.disconnect([token.token_id])
            else:
                side = rng.choice(("BUY", "SELL"))
                p = rng.randrange(2, 20) if side == "BUY" else rng.randrange(21, 40)
                service.message(
                    dict(
                        event_type="price_change",
                        timestamp=str(ts),
                        market=token.condition_id,
                        price_changes=[
                            dict(
                                asset_id=token.token_id,
                                side=side,
                                price=f"0.{p:03d}",
                                size=str(rng.randrange(0, 40)),
                            )
                        ],
                    ),
                    {token.token_id},
                )
            book = r.books[token.token_id]
            if received:
                assert published_levels(received, token) == tuple(
                    [(p, q) for p, q in side_levels] for side_levels in python_levels(book)
                ), step
        # Both paths ran: complete books after (re)connect, changed levels otherwise.
        assert True in snapshot_kinds and False in snapshot_kinds
        asyncio.run(service.close())
    finally:
        r.close()


def test_paused_test_account_monitors_only_owned_markets_and_start_restores_all(tmp_path):
    reference, clock, token = setup(tmp_path / "reference")
    reference.close()
    from dataclasses import replace

    other = replace(
        token, token_id="2", event_id="event-2", market_id="market-2", condition_id="c2"
    )
    r = TestRuntime(tmp_path / "t.sqlite", clock=clock)
    try:
        r.add_tokens([token, other])
        r.update_preferences({"maxBuyPriceCents": "3", "orderAmount": "2"})
        assert r.status == "PAUSED"
        r.refresh_eligibility()
        assert r.monitored == set() and r.events == {}
        r.start()
        assert r.monitored == {token.token_id, other.token_id}
        # Buy one market, then pause: only the owned market stays monitored.
        r.book(token.token_id, [(15_000, 100_000_000)], [(20_000, 100_000_000)], 1000)
        assert token.token_id in {c["token_id"] for c in r.business["cycles"].values()}
        r.pause()
        r.refresh_eligibility()
        assert r.monitored == {token.token_id}
        # A PAUSED account still sells its position at the target.
        r.book(token.token_id, [(500_000, 1_000_000_000)], [(510_000, 100_000_000)], 2000)
        assert any(i["side"] == "SELL" for i in r.store.intents().values())
    finally:
        r.close()


def test_start_subscribes_a_previously_idle_paused_account_at_once(tmp_path, monkeypatch):
    from pm_nautilus.test_market import TestMarketHub

    from test_market_efficiency import IdleSocket

    reference, clock, token = setup(tmp_path / "reference")
    reference.close()
    monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **k: IdleSocket())

    async def run():
        hub = TestMarketHub()
        runtime = TestRuntime(tmp_path / "t.sqlite", clock=clock)
        service = TestMarketService(runtime, hub=hub)
        try:
            runtime.add_tokens([token])
            await service.sync_subscriptions()
            assert service.desired_subscription_ids() == set() and not hub.active_groups
            service._scan_finished_at = 0.0
            await service.start_async()
            assert service.desired_subscription_ids() == {token.token_id}
            assert set().union(*hub.active_groups.values()) == {token.token_id}
            runtime.pause()
            runtime.refresh_eligibility()
            await service.sync_subscriptions()
            assert not set().union(*hub.active_groups.values())
        finally:
            await service.close()
            await hub.close()
            runtime.close()

    asyncio.run(run())


def test_frames_without_an_idle_accounts_tokens_skip_it_unless_work_is_pending(
    tmp_path, monkeypatch
):
    from pm_nautilus.test_market import TestMarketHub

    from test_market_efficiency import IdleSocket

    reference, clock, token = setup(tmp_path / "reference")
    reference.close()
    monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **k: IdleSocket())

    async def run():
        hub = TestMarketHub()
        active = TestRuntime(tmp_path / "a.sqlite", clock=clock)
        idle = TestRuntime(tmp_path / "i.sqlite", clock=clock)
        services = [TestMarketService(r, hub=hub) for r in (active, idle)]
        drains = []
        try:
            for r in (active, idle):
                r.add_tokens([token])
            active.start()
            await services[0].sync_subscriptions()
            monkeypatch.setattr(idle, "drain", lambda: drains.append(True))
            idle.dirty.clear()
            change = dict(
                event_type="price_change",
                timestamp="2000",
                market=token.condition_id,
                price_changes=[dict(asset_id=token.token_id, side="BUY", price="0.015", size="9")],
            )
            hub.message(public_book(token), {token.token_id})
            hub.message(change, {token.token_id})
            assert drains == [] and active.books[token.token_id].ready
            idle.dirty.add("pending-event")  # Pending work keeps the original call.
            hub.message(dict(change, timestamp="2001"), {token.token_id})
            assert drains == [True]
        finally:
            for service in services:
                await service.close()
            await hub.close()
            active.close()
            idle.close()

    asyncio.run(run())


def test_paused_account_drops_deferred_work_for_markets_it_no_longer_monitors(tmp_path):
    reference, clock, token = setup(tmp_path / "reference")
    reference.close()
    r = TestRuntime(tmp_path / "t.sqlite", clock=clock)
    try:
        r.add_tokens([token])
        r.start()
        r.book(token.token_id, [(15_000, 100_000)], [(900_000, 100_000)], 1)
        r.pause()
        r.refresh_eligibility()
        assert r.monitored == set() and r.dirty == set()
        r.start()  # START still evaluates every eligible Event.
        assert token.event_id in r.evaluations
    finally:
        r.close()
