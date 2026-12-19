"""Real loopback WebSockets. No venue, trading or public network access."""

import asyncio
import time
from datetime import datetime

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close, OP_CLOSE, OP_PING, OP_PONG, Frame
from websockets.protocol import State
from websockets.http11 import Request
from websockets.server import ServerProtocol

from pm_nautilus.market import PublicMarketHub
from pm_nautilus.market_feed import MarketFeed
from pm_nautilus.market_stream import _PingPressure
from test_market_buffered_close import connected


@pytest.mark.parametrize("signal", ["ReadPause", "LoopLag", "NoLocalSignal", "ReadPauseAndLoopLag"])
def test_real_keepalive_timeout_with_and_without_backpressure(monkeypatch, signal):
    async def run():
        flood = signal.startswith("ReadPause")
        block = signal.endswith("LoopLag")
        sent_pongs = []
        client_paused = []
        hub = PublicMarketHub()
        hub.scan_status["scanning"] = flood
        group = ("1",)
        hub.active_groups[group] = {"1"}

        async def peer(reader, writer):
            server = ServerProtocol()
            try:
                while data := await reader.read(65536):
                    server.receive_data(data)
                    ping = False
                    for event in server.events_received():
                        if isinstance(event, Request):
                            server.send_response(server.accept(event))
                            if flood:
                                # Exceed the unmodified 16-frame high water mark.
                                for _ in range(32):
                                    server.send_text(b"{}")
                        elif event.opcode == OP_PING:
                            ping = event.data
                            client_paused.append(hub.sockets[group].read_paused())
                    outgoing = server.data_to_send()
                    if ping and block:
                        # Deliberately stall the loop while a reply is outstanding.
                        asyncio.get_running_loop().call_later(0.02, time.sleep, 0.45)
                    if ping and not flood:
                        continue  # Silent peer. No Pong on this connection.
                    for packet in outgoing:
                        if not packet:
                            return
                        writer.write(packet)
                    await writer.drain()
                    if ping:
                        sent_pongs.append((ping, outgoing))
            except ConnectionError:
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(peer, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        def local_connect(url, **kwargs):
            assert kwargs.pop("ping_interval") == kwargs.pop("ping_timeout") == 10
            assert kwargs.pop("close_timeout") == 2
            kwargs.pop("ssl")
            return connect(
                f"ws://127.0.0.1:{port}",
                ping_interval=0.1,
                ping_timeout=1 if block else 0.5,
                close_timeout=0.1,
                proxy=None,
                **kwargs,
            )

        async def stalled_consumer(ws, group):
            # Don't drain recv() while the producer outruns the consumer.
            await ws.wait_closed()
            await ws.reject_buffered()

        def stop(group, key, exc):
            assert isinstance(exc, ConnectionClosedError)
            assert exc.sent == Close(1011, "keepalive ping timeout")
            hub.closed = True

        monkeypatch.setattr("pm_nautilus.market.connect", local_connect)
        monkeypatch.setattr(hub, "socket_error", stop)
        if flood:
            monkeypatch.setattr(hub, "receive", stalled_consumer)
        try:
            async with server:
                await asyncio.wait_for(hub.socket(group), 4)
            assert client_paused == [flood]
            assert bool(sent_pongs) == flood
            if flood:
                ping, outgoing = sent_pongs[0]
                assert outgoing == [Frame(OP_PONG, ping).serialize(mask=False)]
            assert not hub.sockets
            info = hub.stream_diagnostics()
            assert info["feed"] == {"keepaliveTimeouts": 1, "keepalive" + signal: 1}
            report = info["groups"][0]["lastKeepaliveTimeout"]
            assert report["signal"] == signal
            assert datetime.fromisoformat(report["at"]).tzinfo
            assert report["waitMs"] >= (980 if block else 480)
            assert 0 <= report["loopCpuPercent"] < 110
            assert report["majorFaults"] >= 0
            assert report["scanObserved"] == flood
            assert report["readPausedAtTimeout"] == flood
            assert (report["sampledReadPausedMs"] >= 250) == flood
            assert (report["maxLoopLagMs"] >= 250) == block
        finally:
            await hub.close()

    asyncio.run(run())


def test_probe_ends_on_pong_timeout_and_transport_loss(monkeypatch):
    probes = []

    def observe(ws, waiter):
        probes.append(_PingPressure(ws, waiter))

    monkeypatch.setattr("pm_nautilus.market_stream._PingPressure", observe)

    async def run():
        ws = connected()
        assert ws.read_paused() is None  # Mock transport doesn't provide a bool.
        waiter = await ws.ping()
        peer = ServerProtocol(state=State.OPEN)
        peer.receive_data(ws.transport.write.call_args.args[0])
        ws.data_received(b"".join(peer.data_to_send()))
        await waiter
        await asyncio.sleep(0)
        assert probes[-1].timer.cancelled()
        assert ws.keepalive_observation is None

        waiter = await ws.ping()
        waiter.cancel()
        await asyncio.sleep(0)
        assert probes[-1].timer.cancelled()
        assert ws.keepalive_observation["signal"] == "Unknown"

        await ws.ping()
        assert ws.keepalive_observation is None
        ws.connection_lost(None)
        await asyncio.sleep(0)
        assert ws.read_paused() is None
        assert len(probes) == 3
        assert probes[-1].timer.cancelled()
        assert ws.keepalive_observation is None

    asyncio.run(run())


def test_pong_resolved_in_same_loop_turn_as_timeout_retains_sample():
    async def run():
        ws = connected()
        waiter = asyncio.get_running_loop().create_future()
        probe = _PingPressure(ws, waiter)
        probe.start = probe.last = probe.clock() - ws.ping_timeout - 0.01
        waiter.set_result(ws.ping_timeout + 0.01)
        await asyncio.sleep(0)
        assert probe.timer.cancelled()
        assert ws.keepalive_observation["signal"] == "LoopLag"
        feed = MarketFeed()
        frame = Close(1001, "going away")
        assert (
            feed.closed_connection(
                ConnectionClosedError(frame, frame, True), ws.keepalive_observation
            )
            is None
        )
        assert feed.counts == {"peerGoingAway": 1}
        ws.connection_lost(None)

    asyncio.run(run())


def test_echoed_close_and_reconnect_do_not_reuse_probe():
    feed = MarketFeed()
    frame = Close(1011, "keepalive ping timeout")
    assert (
        feed.closed_connection(ConnectionClosedError(frame, frame, True), {"signal": "LoopLag"})
        is None
    )
    assert feed.closed_connection(ConnectionClosedError(None, frame)) is None
    assert feed.counts == {"peerOtherCloses": 1, "keepaliveTimeouts": 1}


def test_stalled_peer_does_not_add_another_heartbeat_after_timeout(monkeypatch):
    """An unresponsive socket must leave the way clear for a fresh subscription."""

    async def run():
        hub = PublicMarketHub()
        group = ("1",)
        hub.active_groups[group] = {"1"}
        close_seen = asyncio.Event()

        async def peer(reader, writer):
            protocol = ServerProtocol()
            try:
                while data := await reader.read(65536):
                    protocol.receive_data(data)
                    for event in protocol.events_received():
                        if isinstance(event, Request):
                            protocol.send_response(protocol.accept(event))
                            for packet in protocol.data_to_send():
                                writer.write(packet)
                            await writer.drain()
                        elif event.opcode == OP_CLOSE:
                            # Do not respond or send EOF. The client must time out.
                            close_seen.set()
            finally:
                writer.close()

        server = await asyncio.start_server(peer, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        def local(url, **kwargs):
            kwargs.pop("ssl")
            # Accelerate only detection. Keep the actual production close deadline.
            kwargs.update(ping_interval=0.1, ping_timeout=0.25, proxy=None)
            return connect(f"ws://127.0.0.1:{port}", **kwargs)

        def stop(group, key, exc):
            assert isinstance(exc, ConnectionClosedError)
            assert exc.sent == Close(1011, "keepalive ping timeout")
            hub.closed = True

        monkeypatch.setattr("pm_nautilus.market.connect", local)
        monkeypatch.setattr(hub, "socket_error", stop)
        try:
            async with server:
                await asyncio.wait_for(hub.socket(group), 6)
            assert close_seen.is_set()
            assert not hub.sockets
            assert hub.feed.counts["keepaliveTimeouts"] == 1
        finally:
            await hub.close()

    asyncio.run(run())
