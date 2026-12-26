"""Public socket input and maintenance. Strategy work belongs to the consumer.

There is exactly one reader. Hand off a decoded message inline to preserve the
order of book changes, budget decisions and callbacks across subscriptions.
Never enqueue decoded depth behind a reconnect or reuse an old membership set.
"""

import asyncio
import resource
import time
from collections import deque
from datetime import datetime, timezone
from math import inf

from websockets.asyncio.client import ClientConnection
from websockets.frames import OP_BINARY, OP_TEXT, Frame
from websockets.protocol import State

from .market_recovery import SnapshotRequests


class _PingPressure:
    """Observe only the protocol Pong wait. No frame hooks or queue manipulation."""

    INTERVAL = 0.1
    SIGNAL = 0.25  # Diagnostic threshold in seconds, never a heartbeat deadline.

    def __init__(self, ws, waiter):
        self.ws = ws
        self.clock = asyncio.get_running_loop().time
        self.start = self.last = self.clock()
        # thread_time follows the single event-loop thread. Major faults
        # belong to the whole process and can also come from file-backed I/O.
        self.cpu = time.thread_time()
        self.faults = resource.getrusage(resource.RUSAGE_SELF).ru_majflt
        self.paused = ws.read_paused()
        self.scan_observed = bool(ws.discovery_status and ws.discovery_status.get("scanning"))
        self.unknown = self.paused is None
        self.paused_time = self.max_lag = 0.0
        self.timer = asyncio.get_running_loop().call_later(self.INTERVAL, self.tick)
        waiter.add_done_callback(self.finish)

    def sample(self):
        now = self.clock()
        paused = self.ws.read_paused()
        elapsed = now - self.last
        lag = elapsed - self.INTERVAL
        self.max_lag = max(self.max_lag, lag)
        # Estimate only between consecutive paused observations. A long
        # scheduler stall doesn't prove reads stayed paused in the gap.
        if self.paused and paused and lag < self.SIGNAL:
            self.paused_time += elapsed
        if paused is None:
            self.unknown = True
        if self.ws.discovery_status and self.ws.discovery_status.get("scanning"):
            self.scan_observed = True
        self.last, self.paused = now, paused

    def tick(self):
        self.sample()
        self.timer = asyncio.get_running_loop().call_later(self.INTERVAL, self.tick)

    def finish(self, waiter):
        self.timer.cancel()
        # websockets 15 awaits this same Future under asyncio.timeout().
        # Its cancellation precedes the close handshake, which can itself
        # take seconds. Only a matching local close publishes this sample.
        # The Pong and deadline callbacks can also run in the same loop
        # turn. A resolved Future can still be followed by a local timeout.
        if not waiter.cancelled() and self.clock() - self.start < self.ws.ping_timeout:
            return
        self.sample()
        pressure = self.paused_time >= self.SIGNAL
        delayed = self.max_lag >= self.SIGNAL
        if pressure:
            signal = "ReadPauseAndLoopLag" if delayed else "ReadPause"
        elif delayed:
            signal = "LoopLag"
        else:
            signal = "Unknown" if self.unknown else "NoLocalSignal"
        elapsed = self.last - self.start
        cpu = time.thread_time() - self.cpu
        faults = resource.getrusage(resource.RUSAGE_SELF).ru_majflt - self.faults
        self.ws.keepalive_observation = {
            "at": datetime.now(timezone.utc).isoformat(),
            "signal": signal,
            "waitMs": round(elapsed * 1000, 2),
            "loopCpuPercent": round(cpu * 100 / elapsed, 1) if elapsed > 0 else None,
            "majorFaults": faults,
            "scanObserved": self.scan_observed,
            "sampledReadPausedMs": round(self.paused_time * 1000, 2),
            "maxLoopLagMs": round(self.max_lag * 1000, 2),
            "readPausedAtTimeout": self.paused,
        }


class MarketConnection(ClientConnection):
    """Revoke depth on the owner loop before any other group can use it.

    websockets 15 flushes the protocol via send_data() for peer closes and
    local keepalive failures. A bare TCP loss can go straight to connection_lost.
    Neither path should wait for a pending recv() or a close handshake.
    """

    on_disconnect = None
    keepalive_observation = None
    discovery_status = None
    _pending_ping = None
    incoming_messages = 0

    def process_event(self, event):
        # Count starts, including fragmented messages already in the protocol
        # buffer. Continuations and protocol control frames don't yield recv().
        if isinstance(event, Frame) and event.opcode in (OP_TEXT, OP_BINARY):
            self.incoming_messages += 1
        super().process_event(event)

    def read_paused(self):
        """A closing or unsupported transport cannot establish backpressure."""
        if self.state is not State.OPEN:
            return None
        try:
            if not self.transport.is_closing():
                reading = self.transport.is_reading()
                if isinstance(reading, bool):
                    return not reading
        except (AttributeError, NotImplementedError, RuntimeError, OSError):
            pass
        return None

    async def ping(self, data=None):
        waiter = await super().ping(data)
        if data is None and self.ping_timeout is not None:
            self.keepalive_observation = None
            self._pending_ping = (asyncio.get_running_loop().time(), waiter)
            _PingPressure(self, waiter)
        return waiter

    def heartbeat_blocked(self):
        """Discovery may yield while an older protocol ping is stuck behind input."""
        if self._pending_ping is None:
            return False
        started, waiter = self._pending_ping
        return (
            not waiter.done()
            and asyncio.get_running_loop().time() - started >= 0.5
            and self.read_paused() is True
        )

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
        self._sent_baselines = deque()
        self._consumed = 0
        self.clock = asyncio.get_running_loop().time
        self.last_pong = self.next_ping = self.clock()
        self.next_recovery = self.next_ping + recovery
        self.timing = owner.feed.timing

    def stamp(self, key):
        self.owner.streams[self.group][key] = datetime.now(timezone.utc).isoformat()

    def _empty_periodic_check(self):
        # A slow write on another socket can hold the shared lock. Only skip
        # waiting when this group needs no work, checked without yielding.
        # READY alone isn't sufficient: a book may already be invalidated.
        owner, group = self.owner, self.group
        if (
            not owner.subscription_lock.locked()
            or self.requests.deadline != inf
            or group in owner._subscription_retries
            or owner.sockets.get(group) is not self.ws
            or owner.streams.get(group, {}).get("state") != "READY"
        ):
            return False
        members = owner.subscription_members(group)
        books = owner.runtime.books
        return bool(members) and all(tid in books and books[tid].ready for tid in members)

    def _record_resubscription(self, sent):
        barrier = self.ws.incoming_messages if isinstance(self.ws, MarketConnection) else 0
        self._sent_baselines.append((barrier, sent))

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
            if periodic and self._empty_periodic_check():
                self.next_recovery = self.clock() + self.recovery
                return
            sent = await self.owner._request_snapshots(self.ws, self.group, self.requests, periodic)
            if sent:
                self._record_resubscription(sent)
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
            sent = await owner.recover_consumer_baselines(group, ws)
            if sent:
                self._record_resubscription(sent)
            owner.refresh_stream_readiness(group)
            await self.maintain()
            # A send cannot have produced this frame's suffix or another
            # message already buffered at write completion. Each batch has
            # its own boundary so later requests cannot postpone earlier ones.
            while self._sent_baselines and self._sent_baselines[0][0] <= self._consumed:
                _, sent = self._sent_baselines.popleft()
                owner.feed.resync_sent(
                    owner.runtime,
                    (
                        tid
                        for tid, request in sent.items()
                        if (book := owner.runtime.books.get(tid)) is not None
                        and book._feed_pending_request is request
                    ),
                )
            deadline = min(self.next_ping, self.next_recovery, self.requests.deadline)
            try:
                async with asyncio.timeout_at(deadline):
                    raw = await ws.recv()
            except TimeoutError:
                continue
            self._consumed += 1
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
            scanning = bool(getattr(owner, "scan_status", {}).get("scanning"))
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
                    self.timing.processed(self.clock() - received, scanning=scanning)
                if changed is not None:
                    await self.changed(changed)
                await asyncio.sleep(0)
                if index + 1 < len(messages) and self.clock() >= min(
                    self.next_ping, self.next_recovery, self.requests.deadline
                ):
                    await self.maintain()
            del messages, previous, allowed
