import asyncio

import pytest

from pm_nautilus.market import MarketService, PublicMarketHub
from pm_nautilus.market_timing import StreamTiming
from pm_nautilus.redemption import RedemptionService
from test_market_efficiency import IdleSocket, public_book
from test_market_feed import level, send, update
from test_runtime import setup


def test_stream_timing_extrema_and_threshold():
    t = StreamTiming()
    for duration in (0.1, 0.03, 0.305):
        t.processed(duration)
    t.ping(0.502)
    t.ping(0.01)
    assert t.snapshot() == {
        "frames": 3,
        "framesAtLeast100ms": 2,
        "maxFrameMs": 305,
        "maxPingDelayMs": 502,
        "groupSeconds": 0,
        "scanFrames": 0,
        "scanP99UpperMs": None,
        "regularP99UpperMs": 400,
    }


@pytest.mark.parametrize("shared", [True, False])
def test_count_processed_frames_not_messages_or_heartbeats(tmp_path, monkeypatch, shared):
    async def run():
        ws = IdleSocket()
        monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **k: ws)
        runtime, _, token = setup(tmp_path)
        hub = PublicMarketHub() if shared else None
        service = MarketService(runtime, hub=hub)
        try:
            await service.sync_subscriptions()
            await send(ws, [public_book(token), public_book(token, timestamp=1001)])
            await ws.queue.put("PONG")
            await send(ws, public_book(token, timestamp=1002))
            assert service.stream_diagnostics()["timing"]["frames"] == 2
            assert not runtime.store.intents()
            assert runtime.held_book_gaps.snapshot()["restored"] == 0
        finally:
            await service.close()
            if hub:
                await hub.close()
            runtime.close()

    asyncio.run(run())


def test_only_new_held_book_baseline_completes_gap(tmp_path, monkeypatch):
    now = 0
    monkeypatch.setattr("pm_nautilus.market_timing.monotonic", lambda: now)
    runtime, _, token = setup(tmp_path)
    service = MarketService(runtime)
    gaps = runtime.held_book_gaps
    try:
        bids, asks = [(15000, 100_000_000)], [(20000, 50_000_000)]
        runtime.book("1", bids, asks, 101)
        runtime.disconnect(["1"])
        assert not gaps.pending
        service.message(public_book(token, quantity="50") | {"epoch": "a", "seq": 40}, {"1"})
        runtime.start()
        runtime.pause()
        assert runtime.business["cycles"]
        changes = runtime.store.db.total_changes
        assert service.message(update(level(42, 20)), {"1"}) == {"1"}
        now = 1
        service.message(update(level(43, 20)), {"1"})
        service.message(public_book(token, timestamp=1011) | {"epoch": "a", "seq": 39}, {"1"})
        assert gaps.snapshot()["oldestWaitingMs"] == 1000
        service.feed.resync_sent(runtime, {"1"})
        now = 1.5
        service.message(public_book(token, timestamp=1012, quantity="50"), {"1"})
        assert gaps.snapshot() == {
            "waiting": 0,
            "oldestWaitingMs": 0,
            "restored": 1,
            "maxRestoredMs": 1500,
            "p99RestoredUpperMs": 2000,
            "heldSeconds": 1.5,
            "missingSeconds": 1.5,
        }
        assert runtime.store.db.total_changes == changes
        runtime.disconnect(["1"])
        now = 2.5
        runtime.disconnect(["1"])
        assert gaps.snapshot()["oldestWaitingMs"] == 1000
        redemption = RedemptionService(runtime, None)
        redemption.identify(token, {"1": 0, "2": 1_000_000})
        claim = runtime.business["claims"][token.condition_id]

        async def settle():
            for _ in range(3):
                await redemption.advance(claim)

        asyncio.run(settle())
        assert claim["state"] == "CREDITED" and not gaps.pending
        assert gaps.restored == 1
    finally:
        asyncio.run(service.close())
        runtime.close()


def test_group_denominator_and_bounded_scan_latency(monkeypatch):
    now = 0
    monkeypatch.setattr("pm_nautilus.market_timing.monotonic", lambda: now)
    t = StreamTiming()
    a = t.start_group()
    now = 10
    b = t.start_group()
    for _ in range(99):
        t.processed(0.001, scanning=True)
    t.processed(4, scanning=True)
    t.processed(0.005)
    now = 20
    t.stop_group(a)
    now = 30
    d = t.snapshot()
    assert d["groupSeconds"] == 40
    assert d["scanFrames"] == 100
    assert d["scanP99UpperMs"] == 1 and d["regularP99UpperMs"] == 5
    t.stop_group(b)
    now += 5
    assert t.snapshot()["groupSeconds"] == 40


def test_position_time_includes_open_and_abandoned_gaps_once(monkeypatch):
    from pm_nautilus.market_timing import HeldBookGaps

    now = 0
    monkeypatch.setattr("pm_nautilus.market_timing.monotonic", lambda: now)
    gaps = HeldBookGaps()
    gaps.position("a", True)
    gaps.position("b", True)
    gaps.lost("not-held")
    now = 1
    gaps.lost("a")
    now = 2
    gaps.lost("a")
    gaps.lost("b")
    now = 3
    assert gaps.snapshot()["missingSeconds"] == 3
    gaps.release("a")
    now = 4
    gaps.ready("b")
    now = 5
    stats = gaps.snapshot()
    assert stats["heldSeconds"] == 8
    assert stats["missingSeconds"] == 4
    assert stats["restored"] == 1 and stats["waiting"] == 0
