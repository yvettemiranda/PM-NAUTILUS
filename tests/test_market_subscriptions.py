"""Subscription planning on local sockets and temporary TEST ledgers."""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from pm_nautilus.market_recovery import SnapshotRequests
from pm_nautilus.market_subscriptions import plan_groups
from pm_nautilus.test_market import TestMarketHub as MarketHub
from pm_nautilus.test_market import TestMarketService, create_market_service
from pm_nautilus.test_runtime import create_runtime
from test_market_availability import Socket, absent_book, idle_socket, raw_market
from test_market_efficiency import IdleSocket, public_book, settle_tasks
from test_market_feed import send
from test_runtime import setup
from test_test_market_efficiency import complete_hub


def fixture_data(path):
    reference, clock, token = setup(path / "reference")
    reference.close()
    return clock, token


def isolated_hub():
    hub = MarketHub(httpx.MockTransport(lambda _: absent_book()))
    hub.socket = idle_socket
    return hub


def test_reopen_sends_one_subscription_and_waits_for_fresh_book(tmp_path):
    """同一连接保留另一合约时，仅重订一次。相同的两次快照不重复购买。"""
    clock, first = fixture_data(tmp_path)
    peer = replace(
        first, token_id="3", market_id="peer-market", condition_id="peer-cond", event_id="event2"
    )

    async def run():
        account = create_runtime(tmp_path / "scratch" / "state.sqlite", clock=clock, mode="TEST")
        hub = isolated_hub()
        service = create_market_service(account, hub=hub)

        def offer(target, when, ask):
            hub.message(
                public_book(target, timestamp=when, bid="0.015", ask=ask, quantity="50"),
                {"1", "3"},
            )
            account.drain()

        try:
            account.add_tokens([first, peer])
            await service.start_async()
            await hub.sync_subscriptions()
            group = next(iter(hub.tasks))
            ws = hub.sockets[group] = Socket()
            hub.stream_state(group, "AWAITING_BOOKS")
            for target in (first, peer):
                offer(target, 100, "0.12")
            await service.observe_market_availability(raw_market(first), first)
            service._availability_next_check.clear()
            await service.observe_market_availability(raw_market(first, archived=False), first)
            assert not account.books["1"].ready and account.books["3"].ready
            assert not account.store.intents()
            for _ in range(2):
                clock.set_time(clock.timestamp_ns() + 6_000_000_000)
                offer(first, 101, "0.02")
                assert account.books["1"].ready
                assert len(account.store.intents()) == 1
            sent = [m["operation"] for m in ws.sent if "1" in m["assets_ids"]]
            assert sent == ["unsubscribe", "subscribe"]
        finally:
            await service.close()
            await hub.close()
            account.close()

    asyncio.run(run())


def test_subscription_plan_protects_existing_consumer_and_preserves_inputs():
    current = {("s1",): {"a", "b"}, ("s2",): {"c", "d"}, ("s3",): {"e"}}
    retained, new = plan_groups(current, {"a", "b", "d", "f"}, protected={"d"})
    assert retained == {("s2",): {"a", "b", "d", "f"}} and not new
    assert current == {("s1",): {"a", "b"}, ("s2",): {"c", "d"}, ("s3",): {"e"}}


def request_baseline(service):
    service.runtime.disconnect(["1"])
    service.runtime.market_recovering.add("1")
    service._availability_fresh_pending.add("1")
    service._availability_subscribe_pending.add("1")
    service._availability_fresh_requested_at["1"] = asyncio.get_running_loop().time()
    service._availability_timestamp_floor["1"] = service.runtime.books["1"].timestamp


@pytest.mark.usefixtures("paused_full_feed")
def test_fresh_baseline_and_periodic_recovery_use_one_retry_clock(tmp_path, monkeypatch):
    async def run():
        async with complete_hub(tmp_path, monkeypatch, service_type=TestMarketService) as state:
            hub, runtimes, services, sockets, token, _ = state
            group, ws = next(iter(hub.tasks)), sockets[0]
            request_baseline(services[0])
            await hub.sync_subscriptions()
            ws.sent.clear()
            requests = SnapshotRequests()
            for expected in (1, 2):
                for service in services:
                    if "1" in service._availability_fresh_requested_at:
                        service._availability_fresh_requested_at["1"] -= 31
                sent = await hub.recover_consumer_baselines(group, ws)
                repeated = await hub._request_snapshots(ws, group, requests, periodic=True)
                if sent or repeated:
                    hub.feed.resync_sent(hub.runtime, sent or repeated)
                assert [json.loads(x)["operation"] for x in ws.sent] == [
                    "unsubscribe",
                    "subscribe",
                ] * expected
                assert all(not r.books["1"].ready for r in runtimes)
            # A real sequence gap on the shared source has its own shorter
            # clock, even when a consumer has a pending baseline request.
            hub.message(public_book(token, timestamp=1001), {"1"})
            assert all(r.books["1"].ready for r in runtimes)
            request_baseline(services[0])
            hub.runtime.books["1"].ready = False
            hub.runtime.books["1"]._feed_resync = True
            requests.add({"1"}, asyncio.get_running_loop().time() - 1)
            await hub._request_snapshots(ws, group, requests, periodic=True)
            assert len(ws.sent) == 6 and hub.feed.counts["resyncRequests"] == 1

    asyncio.run(run())


@pytest.mark.parametrize("during_write", ["unchanged", "new-request", "failure"])
def test_reopening_on_new_socket_acknowledges_only_requests_sent(
    tmp_path, monkeypatch, during_write
):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        class PendingSocket(IdleSocket):
            async def send(self, msg):
                await super().send(msg)
                if '"type": "market"' in msg:
                    started.set()
                    await release.wait()
                    if during_write == "failure":
                        raise ConnectionError("incomplete initial subscription")

        ws = PendingSocket()
        monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **kw: ws)
        clock, token = fixture_data(tmp_path)
        runtime = create_runtime(tmp_path / "state.sqlite", clock=clock)
        hub = MarketHub()
        service = create_market_service(runtime, hub=hub)
        syncing = None
        try:
            runtime.add_tokens([token])
            await service.start_async()
            request_baseline(service)
            await service.sync_subscriptions()
            await asyncio.wait_for(started.wait(), 1)
            assert service._availability_subscribe_pending == {"1"}
            syncing = asyncio.create_task(service.sync_subscriptions())
            await settle_tasks()
            if during_write == "new-request":
                service._availability_fresh_requested_at["1"] += 0.1
            release.set()
            await asyncio.wait_for(syncing, 1)
            await settle_tasks()
            subscriptions = [json.loads(msg) for msg in ws.sent if msg.startswith("{")]
            assert subscriptions[0] == {
                "type": "market",
                "assets_ids": ["1"],
                "custom_feature_enabled": True,
            }
            if during_write == "new-request":
                assert subscriptions[1:] == [{"operation": "subscribe", "assets_ids": ["1"]}]
            else:
                assert len(subscriptions) == 1
            if during_write == "failure":
                assert service._availability_subscribe_pending == {"1"}
                assert not hub.sockets
            else:
                assert not service._availability_subscribe_pending
            assert runtime.market_recovering == {"1"} and not runtime.books["1"].ready
            assert not hub.subscription_lock.locked()
        finally:
            release.set()
            if syncing is not None:
                await asyncio.gather(syncing, return_exceptions=True)
            await service.close()
            await hub.close()
            runtime.close()

    asyncio.run(run())


@pytest.mark.usefixtures("paused_full_feed")
def test_two_accounts_share_one_refresh_and_a_stalled_write_retries(tmp_path, monkeypatch):
    async def run():
        async with complete_hub(tmp_path, monkeypatch, service_type=TestMarketService) as state:
            hub, runtimes, services, sockets, token, _ = state
            for service in services:
                request_baseline(service)
            sent = []

            async def stall_first(message):
                sent.append(json.loads(message))
                if len(sent) == 1:
                    await asyncio.Event().wait()

            monkeypatch.setattr("pm_nautilus.market.SUBSCRIPTION_SEND_TIMEOUT", 0.01)
            sockets[0].send = stall_first
            await asyncio.wait_for(hub.sync_subscriptions(), 1)
            assert not hub.subscription_lock.locked() and hub._subscription_retries
            assert hub.feed.counts["subscriptionSendFailures"] == 1
            assert all(s._availability_subscribe_pending == {"1"} for s in services)
            await hub.sync_subscriptions()
            await hub.sync_subscriptions()
            assert sent == [{"operation": "subscribe", "assets_ids": ["1"]}] * 2
            assert not hub._subscription_retries
            assert all(not s._availability_subscribe_pending for s in services)
            assert all(not r.books["1"].ready and r.market_recovering for r in runtimes)
            hub.message(public_book(token, timestamp=1001), {"1"})
            assert all(r.books["1"].ready and not r.market_recovering for r in runtimes)

    asyncio.run(run())


@pytest.mark.usefixtures("paused_full_feed")
def test_cancel_after_removal_retries_only_unfinished_addition(tmp_path, monkeypatch):
    async def run():
        async with complete_hub(tmp_path, monkeypatch, service_type=TestMarketService) as state:
            hub, runtimes, _, sockets, token, _ = state
            group = next(iter(hub.active_groups))
            hub.active_groups[group].add("obsolete")
            added = replace(token, token_id="2", event_id="new", market_id="new-market")
            runtimes[1].add_tokens([added])
            calls, blocked = [], asyncio.Event()

            async def wait_on_subscribe(message):
                calls.append(json.loads(message))
                if len(calls) == 2:
                    blocked.set()
                    await asyncio.Event().wait()

            sockets[0].send = wait_on_subscribe
            syncing = asyncio.create_task(hub.sync_subscriptions())
            await asyncio.wait_for(blocked.wait(), 1)
            syncing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await syncing
            assert not hub.subscription_lock.locked() and hub._subscription_retries
            assert not runtimes[1].books["2"].ready
            await hub.sync_subscriptions()
            assert not hub._subscription_retries
            assert calls == [
                {"operation": "unsubscribe", "assets_ids": ["obsolete"]},
                {"operation": "subscribe", "assets_ids": ["2"]},
                {"operation": "subscribe", "assets_ids": ["2"]},
            ]
            assert all(r.books["1"].ready for r in runtimes)

    asyncio.run(run())


@pytest.mark.usefixtures("paused_full_feed")
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("blocked_op", ["unsubscribe", "subscribe"])
def test_delayed_book_during_cancelled_rotation_never_acknowledges_a_write(
    tmp_path, monkeypatch, shared, blocked_op
):
    async def run():
        ws = IdleSocket()
        monkeypatch.setattr("pm_nautilus.market.connect", lambda *a, **kw: ws)
        clock, peer = fixture_data(tmp_path)
        runtime = create_runtime(tmp_path / "state.sqlite", clock=clock)
        returning = replace(peer, token_id="2", event_id="e2", market_id="m2", condition_id="c2")
        removed = replace(peer, token_id="3", event_id="e3", market_id="m3", condition_id="c3")
        hub = MarketHub() if shared else None
        service = create_market_service(runtime, hub=hub)
        owner = hub or service
        syncing = None
        try:
            runtime.add_tokens([peer, returning, removed])
            await service.sync_subscriptions()
            await send(ws, [public_book(t) for t in (peer, returning, removed)])
            group = next(iter(owner.tasks))
            runtime.disconnect({"2"})
            runtime.market_availability["2"] = {"status": "UNAVAILABLE"}
            await service.sync_subscriptions()
            del runtime.market_availability["2"]
            if not shared:
                # Standalone slots are reused specifically for reopened assets.
                service._availability_fresh_pending.add("2")
            runtime.disconnect({"3"})
            runtime.market_availability["3"] = {"status": "UNAVAILABLE"}
            blocked, calls = asyncio.Event(), []
            original = ws.send

            async def stall(raw):
                if raw.startswith("{"):
                    update = json.loads(raw)
                    calls.append((update["operation"], update["assets_ids"]))
                    if not blocked.is_set() and update["operation"] == blocked_op:
                        blocked.set()
                        await asyncio.Event().wait()
                await original(raw)

            ws.send = stall
            syncing = asyncio.create_task(service.sync_subscriptions())
            await asyncio.wait_for(blocked.wait(), 1)
            await send(ws, [public_book(returning, 1001), public_book(peer, 1002)])
            assert runtime.books["1"].timestamp == 1002_000_000
            assert not runtime.books["2"].ready
            assert not owner.runtime.books["2"].ready
            assert owner.streams[group]["state"] == "AWAITING_BOOKS"
            syncing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await syncing
            await send(ws, public_book(returning, 1003))
            assert not runtime.books["2"].ready
            await service.sync_subscriptions()
            await service.sync_subscriptions()
            assert calls == [
                ("unsubscribe", ["3"]),
                (blocked_op, ["3"] if blocked_op == "unsubscribe" else ["2"]),
                ("subscribe", ["2"]),
            ]
            assert not owner._subscription_retries
            assert not runtime.books["2"].ready
            # A legitimate snapshot racing send completion can also be lost.
            # The next periodic recovery still requests only this missing book.
            await owner._request_snapshots(ws, group, SnapshotRequests(), periodic=True)
            assert calls[-2:] == [("unsubscribe", ["2"]), ("subscribe", ["2"])]
            await send(ws, public_book(returning, 1004))
            assert runtime.books["2"].ready and runtime.books["1"].ready
            assert owner.streams[group]["state"] == "READY"
        finally:
            if syncing is not None:
                syncing.cancel()
                await asyncio.gather(syncing, return_exceptions=True)
            await service.close()
            if hub:
                await hub.close()
            runtime.close()

    asyncio.run(run())


@pytest.mark.usefixtures("paused_full_feed")
@pytest.mark.parametrize("replace_socket", [False, True])
def test_failed_removal_retries_only_on_same_socket(tmp_path, monkeypatch, replace_socket):
    async def run():
        async with complete_hub(tmp_path, monkeypatch, service_type=TestMarketService) as state:
            hub, runtimes, _, sockets, token, _ = state
            group = next(iter(hub.active_groups))
            hub.active_groups[group].add("obsolete")
            calls = []

            async def fail_once(message):
                calls.append(json.loads(message))
                if len(calls) == 1:
                    raise ConnectionError("failed removal")

            sockets[0].send = fail_once
            await hub.sync_subscriptions()
            assert hub._subscription_retries and hub._complete_test_plan is None
            assert hub.active_groups[group] == {token.token_id}
            if replace_socket:
                hub.socket_closed(group)
                assert not hub._subscription_retries
                replacement = IdleSocket()
                hub.socket_opened(group, replacement)
            await hub.sync_subscriptions()
            await hub.sync_subscriptions()
            expected = {"operation": "unsubscribe", "assets_ids": ["obsolete"]}
            assert calls == [expected] * (1 if replace_socket else 2)
            if replace_socket:
                assert not replacement.sent
            assert not hub._subscription_retries and hub._complete_test_plan is not None
            assert all(r.books["1"].ready for r in runtimes)

    asyncio.run(run())
