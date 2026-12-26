"""模拟旧快照到达时的 TEST 订单，所有消息均从内存队列送入。"""

import asyncio

import pytest
from test_market_efficiency import IdleSocket, public_book
from test_market_feed import level, send, update
from test_runtime import setup

from pm_nautilus.test_market import TestMarketHub, TestMarketService
from pm_nautilus.test_runtime import TestRuntime


@pytest.mark.parametrize("shared", [False, True], ids=["direct", "shared"])
@pytest.mark.parametrize(
    "age_ms", [None, 600_000, 11], ids=["in-order", "stale-snapshot", "small-skew"]
)
def test_old_snapshot_cannot_open_a_position(tmp_path, monkeypatch, shared, age_ms):
    stale = age_ms is not None

    async def run():
        ws = IdleSocket()
        monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **k: ws)
        ref, clock, token = setup(tmp_path / "ref")
        ref.close()
        runtime = TestRuntime(tmp_path / "test.sqlite", clock=clock)
        runtime.add_tokens([token])
        hub = TestMarketHub() if shared else None
        service = TestMarketService(runtime, hub=hub)
        now = clock.timestamp_ns() // 1_000_000
        try:
            runtime.start()
            await service.sync_subscriptions()
            await send(
                ws,
                public_book(token, timestamp=now, bid="0.001", ask="0.08")
                | {"epoch": "a", "seq": 100},
            )
            book = runtime.books["1"]
            assert book.ready and not runtime.store.intents()
            if stale:
                await send(ws, public_book(token, timestamp=now - age_ms))
            else:
                await send(ws, public_book(token, timestamp=now + 1) | {"epoch": "a", "seq": 101})
            orders_after_snapshot = len(runtime.store.intents())
            qty = sum(c["quantity"] for c in runtime.business["cycles"].values())
            await send(ws, update(level(120 if stale else 102, 47), at=now + 1000))
            observed = (orders_after_snapshot, len(runtime.store.intents()), book.ready, qty)
            assert observed == ((0, 0, False, 0) if stale else (1, 1, True, 50_000_000)), observed
        finally:
            await service.close()
            if hub:
                await hub.close()
            runtime.close()

    asyncio.run(run())
