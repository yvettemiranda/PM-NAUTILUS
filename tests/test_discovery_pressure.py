"""Discovery backpressure has no effect on publication, heartbeat or trade rules."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from nautilus_trader.common.component import TestClock

from pm_nautilus.market import MarketService
from pm_nautilus.market_stream import MarketConnection
from pm_nautilus.test_market import TestMarketHub, create_market_service
from pm_nautilus.test_runtime import TestRuntime
from test_market import category_response
from test_market_scan_schedule import discovered_event


@asynccontextmanager
async def world(tmp_path):
    runtime = TestRuntime(tmp_path / "test.sqlite", clock=TestClock())
    hub = TestMarketHub(transport=httpx.MockTransport(category_response))
    service = create_market_service(runtime, hub=hub)
    hub.sync_subscriptions = AsyncMock()
    hub.discovery_page = AsyncMock(
        side_effect=[
            {"events": [discovered_event()], "next_cursor": "last"},
            {"events": []},
        ]
    )
    try:
        yield hub, service, runtime
    finally:
        hub.sockets.clear()
        await service.close()
        await hub.close()
        runtime.close()


def paused_socket(hub):
    ws = Mock(spec=MarketConnection)
    ws.read_paused.return_value = True
    hub.sockets["group"] = ws
    return ws


@pytest.mark.parametrize("mode", ["idle", "unknown", "startup", "mixed", "stalled"])
def test_only_open_paused_test_sockets_yield_between_valid_pages(tmp_path, monkeypatch, mode):
    async def run():
        async with world(tmp_path) as (hub, service, runtime):
            ws = paused_socket(hub)
            other = None
            if mode == "mixed":
                other = Mock(
                    spec=MarketService, closed=False, storage_available=True, unsupported_ticks={}
                )
                other.market_scope.return_value = (False, False)
                hub.services.add(other)
            elif mode == "idle":
                ws.read_paused.return_value = False
            elif mode == "unknown":
                ws.read_paused.return_value = None
            elif mode == "startup":
                hub.sockets.clear()
            slept = []

            async def release(delay):
                assert hub.discovery_page.await_count == 1
                assert not hub.runtime.tokens and not runtime.tokens
                slept.append(delay)
                ws.read_paused.return_value = False

            monkeypatch.setattr(asyncio, "sleep", release)
            try:
                # Only the source part, without applying discovery to the mock LIVE consumer.
                await MarketService.scan(hub)
            finally:
                if other is not None:
                    hub.services.remove(other)
            assert slept == ([0.05] if mode == "stalled" else [])
            assert hub.feed.counts["scanYieldPages"] == len(slept)
            assert hub.discovery_page.await_count == 2
            assert hub.discovery_page.await_args.kwargs["after_cursor"] == "last"
            assert set(hub.runtime.tokens) == {"1001", "1002"}
            assert not runtime.store.intents()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["generation", "cancel", "close"])
def test_interrupted_wait_cannot_publish_a_partial_catalog(tmp_path, monkeypatch, change):
    async def run():
        async with world(tmp_path) as (hub, service, runtime):
            ws = paused_socket(hub)

            async def interrupt(delay):
                ws.read_paused.return_value = False
                if change == "cancel":
                    raise asyncio.CancelledError
                if change == "generation":
                    hub.runtime.store.generation = "new-generation"
                else:
                    hub.closed = True

            monkeypatch.setattr(asyncio, "sleep", interrupt)
            try:
                if change == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await MarketService.scan(hub)
                else:
                    await MarketService.scan(hub)
                assert hub.discovery_page.await_count == 1
                assert not runtime.tokens and not hub.runtime.tokens
                assert not hub.scan_status["scanning"]
                assert not runtime.store.intents()
            finally:
                hub.closed = False

    asyncio.run(run())


def test_continuous_read_pause_does_not_starve_discovery(tmp_path, monkeypatch):
    async def run():
        async with world(tmp_path) as (hub, service, runtime):
            paused_socket(hub)
            waits = []

            async def step(delay):
                waits.append(delay)

            monkeypatch.setattr(asyncio, "sleep", step)
            assert await hub._yield_to_quotes(0) == 0
            assert not waits
            assert await hub._yield_to_quotes(0.11) == pytest.approx(0.11, abs=0.005)
            assert sum(waits) <= 0.111
            waits.clear()
            assert await hub._yield_to_quotes(90) == pytest.approx(1, abs=0.005)
            assert sum(waits) <= 1.001
            assert hub.feed.counts["scanYieldPages"] == 2

    asyncio.run(run())


def test_real_protocol_backpressure_resumes_without_losing_a_frame(tmp_path):
    from test_market_buffered_close import connected, frame

    async def run():
        async with world(tmp_path) as (hub, service, runtime):
            ws = connected()
            hub.sockets["group"] = ws
            transport = ws.transport
            transport.is_reading.return_value = True

            def reading(value):
                transport.is_reading.return_value = value

            transport.pause_reading.side_effect = lambda: reading(False)
            transport.resume_reading.side_effect = lambda: reading(True)
            ws.data_received(b"".join(frame(i) for i in range(32)))
            assert ws.read_paused() is True
            received = []

            async def consume():
                assert hub.discovery_page.await_count == 1
                assert not hub.runtime.tokens
                for _ in range(32):
                    received.append(await ws.recv())

            task = asyncio.create_task(consume())
            try:
                await MarketService.scan(hub)
                await asyncio.wait_for(task, 1)
                assert received == [str(i) for i in range(32)]
                assert ws.read_paused() is False
                assert hub.feed.counts["scanYieldPages"] == 1
                assert hub.discovery_page.await_count == 2
                assert set(hub.runtime.tokens) == {"1001", "1002"}
                assert not runtime.store.intents()
            finally:
                ws.connection_lost(None)

    asyncio.run(run())


def test_only_delayed_protocol_ping_with_paused_reads_gets_a_reserve(tmp_path):
    from websockets.protocol import State
    from websockets.server import ServerProtocol
    from test_market_buffered_close import connected

    async def run():
        async with world(tmp_path) as (hub, service, runtime):
            ws = connected()
            hub.sockets["group"] = ws
            ws.transport.is_reading.return_value = False
            try:
                assert not ws.heartbeat_blocked()
                waiter = await ws.ping()
                assert not ws.heartbeat_blocked()
                ws._pending_ping = (asyncio.get_running_loop().time() - 1, waiter)
                ws.transport.is_reading.return_value = True
                assert not ws.heartbeat_blocked()
                ws.transport.is_reading.return_value = False
                assert ws.heartbeat_blocked()
                peer = ServerProtocol(state=State.OPEN)
                peer.receive_data(ws.transport.write.call_args.args[0])
                asyncio.get_running_loop().call_soon(
                    ws.data_received, b"".join(peer.data_to_send())
                )
                assert await hub._yield_to_heartbeat(1) >= 0.05
                assert waiter.done() and not waiter.cancelled() and not ws.heartbeat_blocked()
                assert await hub._yield_to_heartbeat(1) == 0
                assert hub.feed.counts["scanHeartbeatWaits"] == 1
                assert hub.feed.counts["scanYieldPages"] == 0
            finally:
                ws.connection_lost(None)

    asyncio.run(run())


def test_heartbeat_wait_has_independent_bound_and_excludes_live(tmp_path, monkeypatch):
    async def run():
        async with world(tmp_path) as (hub, service, runtime):
            ws = paused_socket(hub)
            ws.heartbeat_blocked.return_value = True
            waits = []

            async def step(delay):
                waits.append(delay)

            monkeypatch.setattr(asyncio, "sleep", step)
            assert await hub._yield_to_heartbeat(0) == 0
            assert await hub._yield_to_heartbeat(90) == pytest.approx(8, abs=0.005)
            assert sum(waits) <= 8.001
            assert await hub._yield_to_heartbeat(0.12) == pytest.approx(0.12, abs=0.005)
            other = Mock(spec=MarketService, closed=False)
            hub.services.add(other)
            try:
                assert await hub._yield_to_heartbeat(90) == 0
            finally:
                hub.services.remove(other)
            assert hub.feed.counts["scanHeartbeatWaits"] == 2

    asyncio.run(run())


@pytest.mark.parametrize("interruption", ["generation", "cancel", "close", "resume"])
def test_last_page_wait_rechecks_before_publishing(tmp_path, monkeypatch, interruption):
    async def run():
        async with world(tmp_path) as (hub, service, runtime):
            ws = paused_socket(hub)
            ws.read_paused.return_value = False
            ws.heartbeat_blocked.side_effect = lambda: hub.discovery_page.await_count == 2

            async def step(delay):
                assert not hub.runtime.tokens and hub.discovery_page.await_count == 2
                ws.heartbeat_blocked.side_effect = None
                ws.heartbeat_blocked.return_value = False
                if interruption == "cancel":
                    raise asyncio.CancelledError
                if interruption == "generation":
                    hub.runtime.store.generation = "replaced"
                if interruption == "close":
                    hub.closed = True

            monkeypatch.setattr(asyncio, "sleep", step)
            try:
                if interruption == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await MarketService.scan(hub)
                else:
                    await MarketService.scan(hub)
                assert bool(hub.runtime.tokens) is (interruption == "resume")
                assert not hub.scan_status["scanning"] and not runtime.store.intents()
            finally:
                hub.closed = False

    asyncio.run(run())
