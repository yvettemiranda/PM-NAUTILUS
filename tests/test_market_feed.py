"""NEX sequence continuity on standalone and shared sockets, without real traffic."""

import asyncio
import json
from dataclasses import asdict, replace
from unittest.mock import AsyncMock

import pytest

from pm_nautilus.market import MarketService, PublicMarketHub
from pm_nautilus.test_market import TestMarketService
from test_market_efficiency import IdleSocket, public_book
from test_runtime import setup
from test_test_market_efficiency import complete_hub


def level(seq, size, tid="1", epoch="a"):
    change = dict(asset_id=tid, price="0.015", size=str(size), side="BUY", hash="")
    if epoch:
        change.update(epoch=epoch, seq=seq)
    return change


def update(*changes, at=1010):
    return dict(
        event_type="price_change", market="condition", timestamp=str(at), price_changes=changes
    )


async def send(ws, messages):
    # The text ping is processed only after the whole preceding batch.
    count = ws.sent.count("PONG")
    await ws.queue.put(json.dumps(messages))
    await ws.queue.put("PING")
    async with asyncio.timeout(3):
        while ws.sent.count("PONG") == count:
            await asyncio.sleep(0)


@pytest.mark.parametrize("shared", [False, True])
def test_local_resubscribe_and_mirrored_outcomes(tmp_path, monkeypatch, shared):
    async def run():
        ws = IdleSocket()
        monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **k: ws)
        runtime, _, token = setup(tmp_path)
        other = replace(token, token_id="2", direction="NO")
        runtime.add_tokens([other])
        hub = PublicMarketHub() if shared else None
        service = MarketService(runtime, hub=hub)
        source = hub or service
        try:
            await service.sync_subscriptions()
            await send(ws, [public_book(token), public_book(other)])
            original = next(iter(source.tasks.values()))
            # The first sequenced change adopts any positive sequence number.
            await send(ws, update(level(42, 60), level(42, 55, "2")))
            a, b = runtime.books["1"], runtime.books["2"]
            assert a.bid.external == {15_000: 60_000_000}
            assert b.bid.external == {15_000: 55_000_000}
            # No prefix on a gapped token; a valid sibling still advances.
            await send(ws, update(level(43, 10), level(43, 20, "2"), level(45, 15)))
            assert not a.ready and not source.runtime.books["1"].ready
            assert a.bid.external == {15_000: 60_000_000}
            assert b.ready and b.bid.external == {15_000: 20_000_000}
            await send(ws, update(level(44, 50), level(44, 0, "2")))
            assert not a.ready and b.ready and not b.bid.external
            async with asyncio.timeout(2):
                while not source.feed.counts["resyncRequests"]:
                    await asyncio.sleep(0.001)
            ops = [json.loads(msg) for msg in ws.sent if '"operation"' in msg]
            assert ops == [
                {"operation": "unsubscribe", "assets_ids": ["1"]},
                {"operation": "subscribe", "assets_ids": ["1"]},
            ]
            await send(ws, public_book(token, timestamp=1011) | {"epoch": "a", "seq": 41})
            assert not a.ready
            await send(ws, [public_book(token, timestamp=1012), update(level(95, 10), at=1013)])
            assert a.ready and a.bid.external == {15_000: 10_000_000}
            assert next(iter(source.tasks.values())) is original
            stats = service.stream_diagnostics()["feed"]
            assert stats["sequenceGaps"] == stats["resyncRequests"] == stats["recoveredBooks"] == 1
            assert stats["staleBooks"] == 1
            assert not runtime.store.intents()
        finally:
            await service.close()
            if hub:
                await hub.close()
            runtime.close()

    asyncio.run(run())


@pytest.mark.usefixtures("paused_full_feed")
def test_shared_test_filter_before_fast_decode_and_keep_shadow(tmp_path, monkeypatch):
    async def run():
        async with complete_hub(tmp_path, monkeypatch, service_type=TestMarketService) as state:
            hub, runtimes, services, sockets, token, _ = state
            first, second = runtimes
            first.start()
            first.pause()
            consumed = dict(first.books["1"].ask.consumed)
            assert consumed
            await send(sockets[0], update(level(3, 25), level(3, 70), level(4, 90)))
            for owner in (*runtimes, hub.runtime):
                assert owner.books["1"].bid.external == {15_000: 90_000_000}
            await send(sockets[0], update(level(1, 10, epoch="new")))
            assert all(not r.books["1"].ready for r in (*runtimes, hub.runtime))
            await send(sockets[0], public_book(token) | {"epoch": "new", "seq": 1})
            assert all(r.books["1"].ready for r in (*runtimes, hub.runtime))
            assert first.books["1"].ask.consumed == consumed
            assert not second.books["1"].ask.consumed
            counters = services[0].stream_diagnostics()["feed"]
            assert counters["duplicateDeltas"] == counters["epochChanges"] == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    ("bad", "counter"),
    [
        (level(3, 30, epoch=None), "unsequencedDeltas"),
        (level(3, 30, epoch="different"), "epochChanges"),
        (level(4, 30), "sequenceGaps"),
        (level(True, 30), "invalidSequence"),
        (level(None, 30), "invalidSequence"),
        (level(3, 30) | {"side": "unknown"}, "invalidSequence"),
    ],
)
def test_broken_delta_blocks_simulated_execution(tmp_path, bad, counter):
    runtime, _, token = setup(tmp_path)
    service = MarketService(runtime)
    try:
        allowed = {"1"}
        service.message(update(level(1, 99)), allowed)  # no baseline
        service.message(public_book(token, bid="0.001") | {"epoch": "a", "seq": 2}, allowed)
        runtime.start()
        assert not runtime.store.intents()
        assert service.message(update(bad), allowed) == {"1"}
        service.message(update(level(3, 80)), allowed)
        assert not runtime.books["1"].ready
        assert not runtime.store.intents() and service.feed.counts[counter] == 1
        service.feed.resync_sent(runtime, {"1"})
        service.message(public_book(token, timestamp=1011), allowed)
        assert runtime.books["1"].ready and runtime.store.intents()
    finally:
        asyncio.run(service.close())
        runtime.close()


def test_clock_skew_new_epoch_cached_snapshot_and_disconnect(tmp_path):
    runtime, _, token = setup(tmp_path)
    service = MarketService(runtime)
    allowed = {"1"}
    try:
        service.message(public_book(token) | {"epoch": "a", "seq": 20}, allowed)
        book = runtime.books["1"]
        assert "_feed_cursor" not in asdict(book)
        service.message(update(level(21, 33), at=999), allowed)
        assert book.bid.external == {15_000: 33_000_000}
        service.message(public_book(token) | {"epoch": "a", "seq": 20}, allowed)
        assert book.bid.external == {15_000: 33_000_000}
        service.message(public_book(token, timestamp=998) | {"epoch": "b", "seq": 0}, allowed)
        assert book.bid.external == {15_000: 100_000_000}
        service.message(update(level(1, 77, epoch="b")), allowed)
        assert book.bid.external == {15_000: 77_000_000}
        service.message(public_book(token, timestamp=999), allowed)
        # A publisher transition cannot be inferred from an unsolicited
        # snapshot. A legacy delta now requires an explicit fresh baseline.
        assert book.ready and book._feed_cursor == ("b", 1)
        assert book.bid.external == {15_000: 77_000_000}
        assert service.message(update(level(None, 10, epoch=None), at=1020), allowed) == {"1"}
        assert not book.ready
        service.feed.resync_sent(runtime, {"1"})
        service.message(public_book(token, timestamp=1020), allowed)
        service.message(update(level(None, 10, epoch=None), at=1021), allowed)
        assert book.ready and book.bid.external == {15_000: 10_000_000}
        service.message(update(level(500, 20), at=1030), allowed)
        runtime.disconnect(["1"])
        service.message(public_book(token, timestamp=500) | {"epoch": "a", "seq": 1}, allowed)
        assert book.ready and book._feed_cursor == ("a", 1)
        assert service.message(public_book(token) | {"epoch": "a"}, allowed) == {"1"}
        assert not book.ready
    finally:
        asyncio.run(service.close())
        runtime.close()


@pytest.mark.parametrize("shared", [False, True])
def test_lifecycle_hints_only_wake_authoritative_checks(tmp_path, monkeypatch, shared):
    async def run():
        now = 1.0
        monkeypatch.setattr("pm_nautilus.market_feed.monotonic", lambda: now)
        runtime, _, token = setup(tmp_path)
        hub = PublicMarketHub() if shared else None
        service = MarketService(runtime, hub=hub)
        source = hub or service
        if hub:
            hub.runtime.add_tokens([token])
            hub.sync_subscriptions = AsyncMock()
        service.on_resolution = AsyncMock()
        authoritative = AsyncMock()
        if hub:
            monkeypatch.setattr(MarketService, "scan", authoritative)
            service.scan = lambda: hub.discover(service)
            hub.apply_discovery = lambda _: None
            hub.discovered_at = asyncio.get_running_loop().time()
        else:
            service.scan = authoritative
        try:
            for _ in range(20):
                source.message(dict(event_type="new_market", market="new"), {"1"})
            assert not source.feed.scan_due()
            now += 2
            assert source.feed.scan_due()
            await service.run_scan()
            authoritative.assert_awaited_once()
            assert not source.feed.scan_due()
            notice = dict(
                event_type="market_resolved", market=token.condition_id, winning_asset_id="1"
            )
            source.message(notice | {"market": "unrelated"}, {"1"})
            assert service.resolution_task is None
            for _ in range(20):
                source.message(notice, {"1"})
            await service.resolution_task
            source.message(notice, {"1"})
            service.on_resolution.assert_awaited_once()
            assert not runtime.business["claims"] and not runtime.business["settled"]
            assert not runtime.store.intents()
            assert not source.feed.scan_due()
            now += 181
            assert source.feed.scan_due()
            await service.run_scan()
            assert authoritative.await_count == 2
            counts = service.stream_diagnostics()["feed"]
            assert counts["hintScans"] == 2 and counts["hintChecks"] == 1
        finally:
            await service.close()
            if hub:
                await hub.close()
            runtime.close()

    asyncio.run(run())
