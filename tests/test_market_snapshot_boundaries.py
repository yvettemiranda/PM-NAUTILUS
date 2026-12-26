"""Local WebSocket framing, subscription writes and snapshot ownership."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from websockets.frames import OP_BINARY, OP_CONT, OP_PING, OP_TEXT, Frame

from pm_nautilus.market import MarketService, PublicMarketHub
from pm_nautilus.market_recovery import SnapshotRequests
from test_market_buffered_close import connected, frame
from test_market_efficiency import public_book
from test_market_feed import level, update
from test_market_subscriptions import request_baseline
from test_runtime import setup
from test_test_market_efficiency import complete_hub


@asynccontextmanager
async def receiving(tmp_path, monkeypatch, shared):
    # Force a write inside the JSON array, without relying on wall-clock delays.
    monkeypatch.setattr(SnapshotRequests, "BATCH_SECONDS", 0)
    monkeypatch.setattr(SnapshotRequests, "MIN_INTERVAL", 60)
    runtime, _, token = setup(tmp_path)
    hub = PublicMarketHub() if shared else None
    service = MarketService(runtime, hub=hub)
    source = hub or service
    if hub:
        hub.runtime.add_tokens([token])
    ws, group = connected(), ("1",)
    source.active_groups[group] = {"1"}
    source.socket_opened(group, ws)
    source.stream_state(group, "AWAITING_BOOKS")
    task = asyncio.create_task(source.receive(ws, group))

    async def until(condition):
        async with asyncio.timeout(2):
            while not condition():
                if task.done():
                    task.result()
                    pytest.fail("reader stopped")
                await asyncio.sleep(0)

    try:
        runtime.start()
        yield runtime, source, ws, token, until
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        source.socket_closed(group)
        ws.connection_lost(None)
        await service.close()
        if hub:
            await hub.close()
        runtime.close()


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("buffer", ["suffix", "queued", "fragment"])
def test_write_does_not_authorize_already_received_depth(tmp_path, monkeypatch, shared, buffer):
    async def run():
        async with receiving(tmp_path, monkeypatch, shared) as state:
            runtime, source, ws, token, until = state
            counts = source.feed.counts
            first = public_book(token, ask="0.10") | {"epoch": "a", "seq": 100}
            gap = update(level(103, 25), at=1010)
            cached = public_book(token, timestamp=1020)
            tail = update(level(105, 40), at=1030)
            # Protocol Ping is consumed internally. Text PING yields one recv().
            ws.data_received(Frame(OP_PING, b"x").serialize(mask=False))
            ws.data_received(Frame(OP_TEXT, b"PING").serialize(mask=False))
            if buffer == "suffix":
                ws.data_received(frame([first, gap, cached, tail]))
            elif buffer == "queued":
                ws.data_received(frame([first, gap]) + frame(cached) + frame(tail))
            else:
                payload = json.dumps(cached).encode()
                start = Frame(OP_BINARY, payload[:5], fin=False).serialize(mask=False)
                ws.data_received(frame([first, gap]) + start)
                await until(lambda: counts["resyncRequests"])
                ws.data_received(Frame(OP_CONT, payload[5:]).serialize(mask=False) + frame(tail))
            await until(lambda: counts["resyncFloorAdvances"] or counts["recoveredBooks"])
            assert counts["resyncRequests"] == counts["resyncFloorAdvances"] == 1
            assert source.runtime.books["1"]._feed_cursor == ("a", 105)
            assert not runtime.books["1"].ready and not runtime.store.intents()
            ws.data_received(frame(public_book(token, timestamp=1029)))
            await until(lambda: counts["staleBooks"] == 2 or counts["recoveredBooks"])
            assert not runtime.books["1"].ready and not runtime.store.intents()
            ws.data_received(frame(public_book(token, timestamp=1030)))
            await until(lambda: counts["recoveredBooks"])
            assert runtime.books["1"].ready and runtime.store.intents()

    asyncio.run(run())


def test_first_request_cannot_release_a_second_gap_in_the_same_frame(tmp_path, monkeypatch):
    async def run():
        async with receiving(tmp_path, monkeypatch, True) as state:
            runtime, source, ws, token, until = state
            first = public_book(token, ask="0.10") | {"epoch": "a", "seq": 100}
            data = [first, update(level(103, 25)), first | {"seq": 103}, update(level(108, 25))]
            ws.data_received(frame(data))
            counts = source.feed.counts
            await until(lambda: counts["sequenceGaps"] == 2)
            # The first request was sent. The second is still cooling down.
            assert counts["resyncRequests"] == counts["recoveredBooks"] == 1
            ws.data_received(frame(public_book(token, timestamp=1020)))
            await until(lambda: counts["staleBooks"] or counts["recoveredBooks"] == 2)
            assert not runtime.books["1"].ready and not runtime.store.intents()
            ws.data_received(frame(public_book(token) | {"epoch": "a", "seq": 108}))
            await until(lambda: counts["recoveredBooks"] == 2)
            assert runtime.books["1"].ready and runtime.store.intents()

    asyncio.run(run())


@pytest.mark.usefixtures("paused_full_feed")
def test_equal_cursor_rejects_regression_but_can_reopen_one_account(tmp_path, monkeypatch):
    async def run():
        async with complete_hub(tmp_path, monkeypatch) as state:
            hub, runtimes, services, _, token, _ = state
            first, second = runtimes
            cursor = {"epoch": "a", "seq": 100}
            safe = public_book(token, timestamp=700000, ask="0.10") | cursor
            hub.message(safe, {"1"})
            first.start()
            request_baseline(services[1])
            before = first.books["1"].revision
            hub.message(public_book(token, timestamp=100000) | cursor, {"1"})
            assert first.books["1"].revision == before and not first.store.intents()
            assert not second.books["1"].ready and hub.feed.counts["staleBooks"] == 1
            hub.message(safe, {"1"})
            assert second.books["1"].ready and not first.store.intents()
            # A genuinely newer sequence can still arrive with clock skew.
            hub.message(public_book(token, timestamp=699989) | cursor | {"seq": 101}, {"1"})
            assert first.store.intents() and first.books["1"].timestamp == 700000_000_000

    asyncio.run(run())
