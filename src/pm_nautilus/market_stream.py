"""Public socket input and maintenance. Strategy work belongs to the consumer.

There is exactly one reader. Hand off a decoded message inline to preserve the
order of book changes, budget decisions and callbacks across subscriptions.
Never enqueue decoded depth behind a reconnect or reuse an old membership set.
"""

import asyncio
from datetime import datetime, timezone

from websockets.asyncio.client import ClientConnection
from websockets.protocol import State

from .market_recovery import SnapshotRequests


class MarketConnection(ClientConnection):
    """Revoke depth on the owner loop before any other group can use it.

    websockets 15 flushes the protocol via send_data() for peer closes and
    local keepalive failures. A bare TCP loss can go straight to connection_lost.
    Neither path should wait for a pending recv() or a close handshake.
    """

    on_disconnect = None

    def _revoke(self):
        callback, self.on_disconnect = self.on_disconnect, None
        if callback is not None:
            callback()

    def send_data(self):
        try:
            super().send_data()
        finally:
            if self.state in (State.CLOSING, State.CLOSED):
                self._revoke()

    def connection_lost(self, exc):
        super().connection_lost(exc)
        self._revoke()

    async def reject_buffered(self):
        # close() is idempotent and reuses the original close deadline. Keep
        # the library's original close code, reason and exception class.
        await self.close()
        raise self.protocol.close_exc from self.recv_exc


class MarketStream:
    def __init__(self, owner, group, ws, *, decode, heartbeat, recovery, send_timeout):
        self.owner = owner
        self.group = group
        self.ws = ws
        self.decode = decode
        self.heartbeat = heartbeat
        self.recovery = recovery
        self.send_timeout = send_timeout
        self.requests = SnapshotRequests()
        self.clock = asyncio.get_running_loop().time
        self.last_pong = self.next_ping = self.clock()
        self.next_recovery = self.next_ping + recovery
        self.timing = owner.feed.timing

    def stamp(self, key):
        self.owner.streams[self.group][key] = datetime.now(timezone.utc).isoformat()

    async def maintain(self):
        now = self.clock()
        if now >= self.next_ping:
            self.timing.ping(now - self.next_ping)
            if now - self.last_pong > self.recovery:
                self.owner.feed.counts["textHeartbeatTimeouts"] += 1
                raise ConnectionError("市场文本心跳PONG超时")
            async with asyncio.timeout(self.send_timeout):
                await self.ws.send("PING")
            self.stamp("lastPingAt")
            self.next_ping = self.clock() + self.heartbeat
        periodic = now >= self.next_recovery
        if periodic or now >= self.requests.deadline:
            await self.owner._request_snapshots(self.ws, self.group, self.requests, periodic)
            if periodic:
                self.next_recovery = self.clock() + self.recovery

    async def changed(self, changed):
        entry = self.owner.streams[self.group]
        if entry["state"] != "AWAITING_BOOKS":
            self.owner.stream_state(self.group, "AWAITING_BOOKS", entry.get("error"))
        if isinstance(changed, set):
            self.requests.add(changed, self.clock())
        else:
            await self.owner._refresh_tick_subscription(self.ws, self.group, changed)

    async def run(self):
        owner, group, ws = self.owner, self.group, self.ws
        while not owner.closed:
            await owner.recover_consumer_baselines(group, ws)
            owner.refresh_stream_readiness(group)
            await self.maintain()
            deadline = min(self.next_ping, self.next_recovery, self.requests.deadline)
            try:
                async with asyncio.timeout_at(deadline):
                    raw = await ws.recv()
            except TimeoutError:
                continue
            # recv() can still yield queued frames after transport loss.
            if isinstance(ws, MarketConnection) and ws.state is not State.OPEN:
                await ws.reject_buffered()
            received = self.clock()
            self.stamp("lastReceivedAt")
            if raw == "PONG":
                self.last_pong = received
                self.stamp("lastPongAt")
                continue
            if raw == "PING":
                async with asyncio.timeout(self.send_timeout):
                    await ws.send("PONG")
                continue

            # Finish decoding the complete frame before delivering any prefix.
            messages = self.decode(raw)
            del raw
            if not isinstance(messages, list):
                messages = [messages]
            # Membership can shrink within a frame, never grow. A subscription
            # completing while we yield must wait for a subsequent frame.
            # Plans replace sets, so only intersect when the group changes.
            previous = allowed = owner.subscription_members(group)
            for index in range(len(messages)):
                if index:
                    # A close during the preceding yield revoked the whole
                    # group. No suffix may rebuild it from this older frame.
                    if isinstance(ws, MarketConnection) and ws.state is not State.OPEN:
                        await ws.reject_buffered()
                    current = owner.subscription_members(group)
                    if current is not previous:
                        allowed = set(allowed).intersection(current)
                        previous = current
                    del current
                changed = owner.message(messages[index], allowed)
                messages[index] = None
                if index + 1 == len(messages):
                    self.timing.processed(self.clock() - received)
                if changed is not None:
                    await self.changed(changed)
                await asyncio.sleep(0)
                if index + 1 < len(messages) and self.clock() >= min(
                    self.next_ping, self.next_recovery, self.requests.deadline
                ):
                    await self.maintain()
            del messages, previous, allowed
