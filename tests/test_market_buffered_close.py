"""Exercise real websockets framing and state transitions without external I/O."""

import asyncio
import json
from unittest.mock import Mock

import pytest
from websockets.client import ClientProtocol
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from websockets.frames import Close, Frame, OP_CLOSE, OP_TEXT
from websockets.protocol import State
from websockets.uri import parse_uri

from pm_nautilus.market import MarketService, PublicMarketHub
from pm_nautilus.market_stream import MarketConnection
from test_market_efficiency import public_book
from test_runtime import setup


def connected():
    # Skip the HTTP handshake only. recv(), the frame buffer, protocol,
    # close details and asyncio transport callbacks use the pinned client.
    ws = MarketConnection(ClientProtocol(parse_uri("wss://example.invalid"), state=State.OPEN))
    transport = Mock(spec=asyncio.Transport)
    transport.is_closing.return_value = False
    transport.can_write_eof.return_value = False
    ws.connection_made(transport)
    ws.response = object()
    return ws


def frame(message):
    return Frame(OP_TEXT, json.dumps(message).encode()).serialize(mask=False)


def peer_close():
    return Frame(OP_CLOSE, Close(1001, "going away").serialize()).serialize(mask=False)


@pytest.mark.parametrize("loss", ["peer", "timeout", "tcp"])
@pytest.mark.parametrize("mid_frame", [False, True])
def test_no_stale_order_after_close_during_recv_or_mid_frame(tmp_path, loss, mid_frame):
    async def run():
        r, _, token = setup(tmp_path)
        hub = PublicMarketHub()
        service = MarketService(r, hub=hub)
        ws = connected()
        group = ("group",)
        hub.active_groups[group] = ids = {token.token_id}
        hub.runtime.add_tokens([token])
        hub.socket_opened(group, ws)
        hub.stream_state(group, "AWAITING_BOOKS")
        task = asyncio.create_task(hub.receive(ws, group))
        try:
            r.update_preferences({"maxBuyPriceCents": "3"})
            r.start()
            await asyncio.sleep(0)
            first = public_book(token, ask="0.10")
            buyable = public_book(token, timestamp=1001)
            ws.data_received(frame([first, buyable] if mid_frame else first))
            await asyncio.sleep(0)
            assert r.books["1"].ready and hub.runtime.books["1"].ready
            assert not r.store.intents()
            if not mid_frame:
                await asyncio.sleep(0)
                ws.data_received(frame(buyable))
            if loss == "peer":
                ws.data_received(peer_close())
            elif loss == "timeout":
                ws.protocol.fail(1011, "keepalive ping timeout")
                ws.send_data()
            else:
                ws.connection_lost(ConnectionError())
            # Never yield to the reader before checking inter-group safety.
            assert not r.books["1"].ready and not hub.runtime.books["1"].ready
            r.evaluate(token.event_id)
            assert not r.store.intents()
            if loss != "tcp":
                assert ws.state is State.CLOSING
                await asyncio.sleep(0)
                assert not r.books["1"].ready and not r.store.intents()
                ws.connection_lost(None)
            with pytest.raises(
                ConnectionClosedOK if loss == "peer" else ConnectionClosedError
            ) as e:
                await asyncio.wait_for(task, 1)
            hub.feed.closed_connection(e.value)
            key = {
                "timeout": "keepaliveTimeouts",
                "peer": "peerGoingAway",
                "tcp": "transportLosses",
            }
            assert hub.feed.counts[key[loss]] == 1
            if loss == "timeout":
                assert e.value.sent.code == 1011 and e.value.sent.reason == "keepalive ping timeout"
            if loss == "peer":
                assert e.value.rcvd.code == 1001
            assert not r.books["1"].ready and not r.store.intents()
            # The exact same quote can trade on a fresh, open replacement.
            replacement = connected()
            hub.socket_closed(group)
            hub.socket_opened(group, replacement)
            hub.message(buyable, ids)
            assert r.books["1"].ready and r.store.intents()
            hub.socket_closed(group)
            replacement.connection_lost(None)
            assert r.books["1"].ready
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.close()
            await hub.close()
            r.close()

    asyncio.run(run())


def test_echoed_close_never_counts_as_local_keepalive_timeout():
    from pm_nautilus.market_feed import MarketFeed

    feed = MarketFeed()
    frame = Close(1011, "keepalive ping timeout")
    feed.closed_connection(ConnectionClosedError(frame, frame, True))
    feed.closed_connection(ConnectionClosedError(frame, frame, False))
    assert feed.counts == {"peerOtherCloses": 1, "keepaliveTimeouts": 1}
