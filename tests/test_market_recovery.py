"""Deterministic recovery timing and socket lifecycle checks."""

import asyncio
import json
from dataclasses import replace
from math import inf

import pytest

from pm_nautilus.market import MarketService
from pm_nautilus.market_recovery import SnapshotRequests
from test_market_efficiency import IdleSocket, public_book
from test_market_feed import level, send, update
from test_runtime import setup


def test_burst_deadline_shares_one_batch_and_filters_recovered_members():
    requests = SnapshotRequests()
    ids = {str(i) for i in range(200)}
    for n in range(200):
        requests.add({str(n)}, n * 0.00015)
    assert requests.deadline == 0.04
    assert requests.collect(0.039, ids) == ([], 0, 0)
    missing = ids - {"5", "81"}
    assert requests.collect(0.04, missing) == (sorted(missing), 198, 0)
    assert requests.collect(0.05, set()) == ([], 0, 0)
    assert requests.deadline == inf


def test_retry_clock_and_periodic_startup_snapshots_do_not_duplicate_requests():
    requests = SnapshotRequests()
    requests.add({"1"}, 0)
    missing = {"1", "2"}
    assert requests.collect(1, missing) == (["1"], 1, 0)
    assert requests.collect(2, missing, periodic=True) == (["2"], 0, 0)
    for due in (3, 7, 15, 31, 61, 91):
        assert requests.deadline == due
        assert requests.collect(due - 0.01, missing) == ([], 0, 0)
        assert requests.collect(due, missing, periodic=True) == (["1", "2"], 1, 1)
    assert requests.collect(121, {"2"}, periodic=True) == (["2"], 0, 0)
    assert requests.deadline == inf


def test_frequent_gaps_do_not_delay_other_assets_or_lose_cooldown():
    requests = SnapshotRequests()
    requests.add({"1"}, 0)
    assert requests.collect(1, {"1"}) == (["1"], 1, 0)
    requests.add({"2"}, 1.01)
    assert requests.collect(1.06, {"2"}) == (["2"], 1, 0)
    requests.add({"1", "3"}, 1.07)
    assert requests.collect(1.12, {"1", "3"}) == (["3"], 1, 0)
    assert requests.deadline == 1.25
    assert requests.collect(1.25, {"1"}) == (["1"], 1, 0)


def test_socket_coalesces_and_retries_only_the_missing_asset(tmp_path, monkeypatch):
    async def run():
        ws = IdleSocket()
        monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **k: ws)
        monkeypatch.setattr(SnapshotRequests, "FIRST_RETRY", 0.12)
        runtime, _, token = setup(tmp_path)
        other = replace(token, token_id="2", direction="NO")
        runtime.add_tokens([other])
        service = MarketService(runtime)
        try:
            await service.sync_subscriptions()
            await send(ws, [public_book(token), public_book(other)])
            await send(ws, update(level(1, 20), level(1, 20, "2")))
            await send(ws, update(level(3, 20), level(3, 20, "2")))
            assert not any(b.ready for b in runtime.books.values())
            counts = service.feed.counts
            async with asyncio.timeout(3):
                while counts["resyncBatches"] < 1:
                    await asyncio.sleep(0.001)
                await send(ws, public_book(token) | {"epoch": "a", "seq": 3})
                await send(ws, public_book(other) | {"epoch": "a", "seq": 2})
                await send(ws, update(level(4, 30)))
                assert runtime.books["1"].bid.external == {15_000: 30_000_000}
                assert not runtime.books["2"].ready
                while counts["resyncBatches"] < 2:
                    await asyncio.sleep(0.001)
            assert [json.loads(x) for x in ws.sent if '"operation"' in x] == [
                {"operation": op, "assets_ids": ids}
                for ids in (["1", "2"], ["2"])
                for op in ("unsubscribe", "subscribe")
            ]
            assert counts["resyncRequests"] == 3 and counts["resyncRetries"] == 1
            assert not runtime.store.intents()
        finally:
            await service.close()
            runtime.close()

    asyncio.run(run())


def test_stalled_send_releases_subscription_lock(tmp_path, monkeypatch):
    async def run():
        runtime, _, _ = setup(tmp_path)
        service = MarketService(runtime)
        ws = IdleSocket()

        async def stalled(msg):
            await asyncio.Event().wait()

        ws.send = stalled
        group = ("1",)
        service.stream_state(group, "AWAITING_BOOKS")
        monkeypatch.setattr("pm_nautilus.market.SUBSCRIPTION_SEND_TIMEOUT", 0.01)
        try:
            with pytest.raises(TimeoutError):
                await service._request_snapshots(ws, group, SnapshotRequests(), True)
            assert not service.subscription_lock.locked()
            assert not runtime.books["1"].ready
        finally:
            await service.close()
            runtime.close()

    asyncio.run(run())


def test_short_connections_back_off_and_invalidate_before_close(tmp_path, monkeypatch):
    async def run():
        runtime, _, _ = setup(tmp_path)
        service = MarketService(runtime)
        group = ("1",)
        delays = []
        closed = []

        class Socket(IdleSocket):
            async def __aexit__(self, *args):
                closed.append((runtime.books["1"].ready, group in service.sockets))
                return False

        async def disconnect(ws, group):
            runtime.book("1", [(15000, 100_000_000)], [(20000, 50_000_000)])
            assert runtime.books["1"].ready
            raise ConnectionError

        async def sleep(seconds):
            delays.append(seconds)
            if len(delays) == 7:
                raise asyncio.CancelledError

        service.receive = disconnect
        monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **k: Socket())
        monkeypatch.setattr("pm_nautilus.market.random.uniform", lambda lo, hi: hi)
        monkeypatch.setattr("pm_nautilus.market.asyncio.sleep", sleep)
        try:
            with pytest.raises(asyncio.CancelledError):
                await service.socket(group)
            assert delays == [1, 2, 4, 8, 16, 30, 30]
            assert closed == [(False, False)] * 7
            assert service.feed.counts["reconnects"] == 7
        finally:
            await service.close()
            runtime.close()

    asyncio.run(run())


def test_replacement_socket_cannot_inherit_heartbeat_or_message_times(tmp_path):
    runtime, _, _ = setup(tmp_path)
    service = MarketService(runtime)
    group = ("1",)
    try:
        service.stream_state(group, "READY")
        service.streams[group].update(
            lastReceivedAt="old",
            lastPingAt="old",
            lastPongAt="old",
            lastKeepaliveTimeout={"signal": "ReadPause"},
        )
        service.stream_state(group, "RECONNECTING", "ConnectionClosedError")
        service.stream_state(group, "CONNECTING", "ConnectionClosedError")
        service.stream_state(group, "AWAITING_BOOKS")
        assert service.streams[group] == {
            "state": "AWAITING_BOOKS",
            "error": None,
            "lastKeepaliveTimeout": {"signal": "ReadPause"},
        }
    finally:
        asyncio.run(service.close())
        runtime.close()


def test_setup_and_stream_timeouts_are_counted_separately(tmp_path, monkeypatch):
    async def run():
        runtime, _, _ = setup(tmp_path)
        service = MarketService(runtime)
        group = ("1",)
        delays = []

        class FailingSetup(IdleSocket):
            async def __aenter__(self):
                raise TimeoutError()

        async def timeout(ws, group):
            raise TimeoutError()

        async def retry(delay):
            delays.append(delay)
            if len(delays) >= 2:
                raise asyncio.CancelledError

        sockets = iter([FailingSetup(), IdleSocket()])
        monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **kw: next(sockets))
        monkeypatch.setattr("pm_nautilus.market.asyncio.sleep", retry)
        service.receive = timeout
        try:
            with pytest.raises(asyncio.CancelledError):
                await service.socket(group)
            assert service.feed.counts == {
                "reconnects": 2,
                "connectionSetupFailures": 1,
                "streamOperationTimeouts": 1,
            }
        finally:
            await service.close()
            runtime.close()

    asyncio.run(run())
