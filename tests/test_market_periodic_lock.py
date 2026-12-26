"""Keep healthy readers moving while another group waits on a snapshot write."""

import asyncio
import json

import pytest
from websockets.frames import OP_TEXT, Frame

from pm_nautilus.market import (
    HEARTBEAT_SECONDS,
    RECOVERY_SECONDS,
    SUBSCRIPTION_SEND_TIMEOUT,
    PublicMarketHub,
)
from pm_nautilus.market_stream import MarketStream
from pm_nautilus.market_subscriptions import SubscriptionUpdate
from test_backtest_engine import tokens
from test_market_buffered_close import connected, frame
from test_market_efficiency import IdleSocket, public_book


def periodic_stream(hub, group, ws):
    hub.active_groups[group] = set(group)
    hub.socket_opened(group, ws)
    hub.stream_state(group, "READY")
    reader = MarketStream(
        hub,
        group,
        ws,
        decode=json.loads,
        heartbeat=HEARTBEAT_SECONDS,
        recovery=RECOVERY_SECONDS,
        send_timeout=SUBSCRIPTION_SEND_TIMEOUT,
    )
    reader.next_recovery = reader.clock()
    return reader


def test_ready_group_drains_pong_and_depth_during_other_groups_stalled_write():
    async def run():
        hub = PublicMarketHub()
        token = tokens()[0]
        hub.runtime.add_tokens([token])
        hub.message(public_book(token), {"1"})
        ws = connected()
        reader = periodic_stream(hub, ("1",), ws)
        slow_ws = IdleSocket()
        slow = periodic_stream(hub, ("2",), slow_ws)
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(raw):
            if raw != "PING":
                started.set()
                await release.wait()

        slow_ws.send = send
        slow_task = asyncio.create_task(slow.maintain())
        task = None
        try:
            await asyncio.wait_for(started.wait(), 1)
            assert hub.subscription_lock.locked()
            # More than the pinned WebSocket client's 16-frame high water
            # mark. Its transport must resume before the slow write completes.
            ws.data_received(
                b"".join(
                    frame(public_book(token, timestamp=1001 + i, quantity=str(40 + i)))
                    for i in range(32)
                )
                + Frame(OP_TEXT, b"PONG").serialize(mask=False)
            )
            ws.transport.pause_reading.assert_called_once()
            hub.scan_status["scanning"] = True
            task = asyncio.create_task(reader.run())
            await asyncio.sleep(0)
            hub.scan_status["scanning"] = False
            async with asyncio.timeout(1):
                while not hub.streams[("1",)].get("lastPongAt"):
                    await asyncio.sleep(0)
            ws.transport.resume_reading.assert_called_once()
            timing = hub.feed.timing.snapshot()
            assert (timing["frames"], timing["scanFrames"]) == (32, 1)
            assert hub.runtime.books["1"].bid.external == {15_000: 71_000_000}
            assert reader.next_recovery > reader.clock()
            assert not slow_task.done()
        finally:
            release.set()
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await slow_task
            ws.connection_lost(None)
            await hub.close()

    asyncio.run(run())


@pytest.mark.parametrize("pending", ["missing", "retry", "addition", "removal"])
def test_snapshot_work_still_waits_for_lock_and_rechecks_membership(pending):
    async def run():
        hub = PublicMarketHub()
        ws, group = IdleSocket(), ("1",)
        reader = periodic_stream(hub, group, ws)
        if pending != "missing":
            hub.runtime.books["1"].snapshot([(15_000, 2)], [(20_000, 2)], 1)
        if pending == "retry":
            reader.requests.add({"1"}, reader.clock() - 1)
        if pending in {"addition", "removal"}:
            change = (
                SubscriptionUpdate(set(), {"2"}, {"1"})
                if pending == "addition"
                else SubscriptionUpdate({"2"}, set())
            )
            hub._subscription_retries[group] = ws, change
        try:
            async with hub.subscription_lock:
                check = asyncio.create_task(reader.maintain())
                await asyncio.sleep(0)
                assert not check.done()
                assert ws.sent == ["PING"]
                hub._subscription_retries.pop(group, None)
                if pending == "addition":
                    hub.active_groups[group] = {"1", "2"}
                if pending == "retry":
                    hub.runtime.disconnect({"1"})
            await asyncio.wait_for(check, 1)
            expected = (
                []
                if pending == "removal"
                else [
                    {"operation": op, "assets_ids": ["2" if pending == "addition" else "1"]}
                    for op in ("unsubscribe", "subscribe")
                ]
            )
            assert [json.loads(msg) for msg in ws.sent[1:]] == expected
        finally:
            await hub.close()

    asyncio.run(run())
