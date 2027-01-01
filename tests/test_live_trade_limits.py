"""Controlled /order transport, TEST fixtures and synthetic clocks only."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from nautilus_trader.model.identifiers import VenueOrderId
from py_clob_client_v2.clob_types import OrderPayload
from py_clob_client_v2.exceptions import PolyApiException
from py_clob_client_v2.http_helpers import helpers

from pm_nautilus.live import LiveExecution
from pm_nautilus.live_trade_limits import LiveClobClient, TradeLimits, WriteBucket, WriteDeferred
from test_live_order_terms import prepared_sell, unsigned_sdk
from test_live_recovery import accept, controlled_runtime, flush
from test_live_submit_cleanup import prepared_order


def test_workers_charge_once_at_actual_start_and_refill_continuously():
    clock = Mock(return_value=0)
    bucket = WriteBucket(40, 60, clock)
    write = Mock(return_value=True)

    def attempt(_):
        try:
            return bucket.call(write)
        except WriteDeferred:
            return False

    with ThreadPoolExecutor(max_workers=16) as pool:
        assert sum(pool.map(attempt, range(100))) == write.call_count == 60
    clock.return_value = 24_999_999
    assert not attempt(0)
    clock.return_value += 1
    assert attempt(0)
    assert not attempt(0)
    limits = TradeLimits()
    assert limits.orders is not limits.cancels
    assert (
        LiveClobClient("https://offline.invalid", 137).trade_limits is LiveClobClient.trade_limits
    )


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_sdk_write_keeps_exact_signed_bytes_and_server_delay(monkeypatch, method):
    sdk = LiveClobClient("https://offline.invalid", 137)
    response = httpx.Response(429, headers={"Retry-After": "45.5"}, json={"error": "slow down"})
    request = Mock(return_value=response)
    monkeypatch.setattr(helpers._http_client, "request", request)
    fn = sdk._post if method == "POST" else sdk._delete
    clock = Mock(return_value=0)
    bucket = WriteBucket(40, 60, clock)
    with pytest.raises(PolyApiException) as err:
        bucket.call(fn, sdk.host + "/order", headers={"X-Test": "ok"}, data='{"x":1}')
    assert err.value.status_code == 429
    assert request.call_count == 1
    assert request.call_args.kwargs["method"] == method
    assert request.call_args.kwargs["content"] == b'{"x":1}'
    assert request.call_args.kwargs["headers"]["X-Test"] == "ok"
    clock.return_value = 45_499_999_999
    with pytest.raises(WriteDeferred):
        bucket.call(request)
    clock.return_value += 1
    assert bucket.call(lambda: "probe") == "probe"
    assert bucket.delay() == 0.025


def test_sdk_cancel_keeps_body_and_network_errors_unknown(monkeypatch):
    sdk = LiveClobClient("https://offline.invalid", 137)
    sdk.assert_level_2_auth = Mock()
    sdk._l2_headers = Mock(return_value={})
    request = Mock(return_value=httpx.Response(200, json={"not_canceled": {}}))
    monkeypatch.setattr(helpers._http_client, "request", request)
    assert sdk.cancel_order(OrderPayload(orderID="fake")) == {"not_canceled": {}}
    assert request.call_args.kwargs["content"] == b'{"orderID":"fake"}'
    request.side_effect = httpx.ReadTimeout("offline")
    with pytest.raises(PolyApiException) as err:
        sdk._post(sdk.host + "/order", data="{}")
    assert err.value.status_code is None
    assert request.call_count == 2


def configure_buy(client):
    client._http_client.create_market_order = Mock(
        return_value=SimpleNamespace(makerAmount=1_000_000, takerAmount=10_000_000)
    )
    client._expected_venue_order_id = Mock(return_value=VenueOrderId("venue-mocked"))


def submit(client, order):
    return LiveExecution._submit_order(
        client, SimpleNamespace(order=order, instrument_id=order.instrument_id)
    )


@pytest.mark.parametrize(
    ("code", "body"),
    [
        (200, {}),
        (200, {"orderID": "venue-mocked"}),
        (200, {"success": 0}),
        (200, {"success": "false", "orderID": "venue-mocked"}),
        (200, {"success": True}),
        (200, {"success": True, "orderID": "venue-other"}),
        (200, []),
        (201, {"success": True, "orderID": "venue-mocked"}),
        (204, None),
        (307, {}),
        (408, {"error": "timeout"}),
    ],
)
def test_ambiguous_post_reserves_original_identity_across_restart(
    tmp_path, monkeypatch, code, body
):
    async def run():
        path = tmp_path / "ambiguous.sqlite"
        sdk = LiveClobClient("https://offline.invalid", 137)
        request = Mock(return_value=httpx.Response(code, json=body))
        monkeypatch.setattr(helpers._http_client, "request", request)
        async with controlled_runtime(path) as r:
            oid, order = await prepared_order(r)
            c = r.client
            configure_buy(c)
            c._http_client.post_order = lambda *_: sdk._post(sdk.host + "/order", data="{}")
            await submit(c, order)
            await flush()
            assert request.call_count == 1 and not r._test_queue_errors
            assert not c.ready and r.status == "PAUSED"
            assert r.store.intent(oid)["submit_unknown"] and not r.store.intent(oid)["terminal"]
            assert r.store.intent(oid)["venue_id"] == "venue-mocked"
            assert r.held_cash() == 1_000_000
            assert not any(
                type(event).__name__ in {"OrderRejected", "OrderDenied"}
                for _, event in r.store.events()
            )
        async with controlled_runtime(path) as recovered:
            assert oid in recovered.client._unknown_submits and not recovered.client.ready
            assert recovered.held_cash() == 1_000_000
            assert recovered.store.intent(oid)["venue_id"] == "venue-mocked"
            assert request.call_count == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    ("result", "rejected"),
    [
        ({"success": True, "orderID": "venue-mocked"}, False),
        ({"success": False, "errorMsg": "insufficient balance", "orderID": ""}, True),
        (PolyApiException(httpx.Response(400, json={"error": "invalid order"})), True),
    ],
)
def test_unambiguous_submit_keeps_adapter_outcome(tmp_path, result, rejected):
    async def run():
        async with controlled_runtime(tmp_path / "clear.sqlite") as r:
            oid, order = await prepared_order(r)
            c = r.client
            configure_buy(c)
            c._http_client.post_order = (
                Mock(side_effect=result)
                if isinstance(result, Exception)
                else Mock(return_value=result)
            )
            await submit(c, order)
            await flush()
            assert c._http_client.post_order.call_count == 1 and not r._test_queue_errors
            assert c.ready and r.status == "RUNNING" and not c._unknown_submits
            assert r.store.intent(oid)["terminal"] is rejected
            assert r.held_cash() == (0 if rejected else 1_000_000)

    asyncio.run(run())


@pytest.mark.parametrize("code", [429, 503])
def test_submit_failure_shares_only_order_cooldown_or_preserves_unknown(tmp_path, code):
    async def run():
        async with controlled_runtime(tmp_path / "buy.sqlite") as r:
            oid, order = await prepared_order(r)
            c = r.client
            configure_buy(c)
            clock = Mock(return_value=0)
            c._trade_limits.orders = WriteBucket(40, 60, clock)
            error = PolyApiException(httpx.Response(code, json={"error": "controlled"}))
            error.retry_after = "9"
            c._http_client.post_order = Mock(side_effect=error)
            await submit(c, order)
            await flush()
            assert c._http_client.post_order.call_count == 1
            assert not r._test_queue_errors and not c._trade_limits.cancels.delay()
            if code == 503:
                assert not c.ready and r.status == "PAUSED"
                assert r.store.intent(oid)["submit_unknown"] and r.held_cash() == 1_000_000
                return
            assert r.store.intent(oid)["terminal"] and r.held_cash() == 0
            assert c.ready and r.status == "RUNNING"
            c._submit_order = AsyncMock()
            clock.return_value = 8_999_999_999
            r.refresh_eligibility()
            r.drain()
            await flush()
            assert len(r.store.intents()) == 1 and "e1" in c._deferred_events
            clock.return_value += 1
            r.book("1", [(500_000, 100_000_000)], [(999_000, 10_000_000)])
            await flush()
            assert len(r.store.intents()) == 1
            r.book("1", [(80_000, 100_000_000)], [(90_000, 100_000_000)])
            await flush()
            assert c._submit_order.await_count == 1
            assert next(iter(r.active_intents("e1").values()))["execution_limit"] == 90_000

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["before_worker", "in_worker"])
def test_local_rate_deferral_releases_only_definitely_unposted_order(tmp_path, stage):
    async def run():
        async with controlled_runtime(tmp_path / "limited.sqlite") as r:
            oid, order = await prepared_order(r)
            c = r.client
            configure_buy(c)
            c._http_client.post_order = Mock()
            bucket = c._trade_limits.orders = WriteBucket(40, 1, lambda: 0)
            if stage == "before_worker":
                bucket.call(lambda: None)
            else:
                # Another write wins the final slot just before this worker starts.
                original = bucket.call

                def race(fn, *args):
                    original(lambda: None)
                    return original(fn, *args)

                bucket.call = race
            await submit(c, order)
            await flush()
            assert r.status == "RUNNING" and c.ready and not r._test_queue_errors
            assert not r.held_cash() and r.store.intent(oid)["terminal"]
            assert not c._unknown_submits and "e1" in c._deferred_events
            c._http_client.post_order.assert_not_called()

    asyncio.run(run())


def test_sell_429_keeps_position_and_subsequent_sell_waits_for_new_decision(tmp_path):
    async def run():
        async with controlled_runtime(tmp_path / "sell.sqlite") as r:
            oid, order = await prepared_sell(r, quantity=10_000_000)
            c = r.client
            c._http_client = unsigned_sdk(r.tokens["1"])
            c._sdk_terms.clear()
            c._expected_venue_order_id = Mock(return_value=VenueOrderId("venue-mocked-sell"))
            c._trade_limits.orders = WriteBucket(40, 60, lambda: 0)
            c._http_client.post_order = Mock(side_effect=PolyApiException(httpx.Response(429)))
            await submit(c, order)
            await flush()
            assert c._http_client.post_order.call_count == 1
            assert r.store.intent(oid)["terminal"] and r.status == "RUNNING"
            assert r.business["cycles"]["e1"]["quantity"] == 10_000_000
            before = len(r.store.intents())
            r.book("1", [(980_000, 100_000_000)], [(990_000, 10_000_000)])
            await flush()
            assert len(r.store.intents()) == before and not r._test_queue_errors

    asyncio.run(run())


def test_cancel_429_and_deferred_cancel_share_a_bucket(tmp_path):
    async def run():
        async with controlled_runtime(tmp_path / "cancel.sqlite") as r:
            oid, order = await prepared_order(r)
            c = r.client
            await accept(r, oid)
            clock = Mock(return_value=0)
            bucket = c._trade_limits.cancels = WriteBucket(80, 1, clock)
            err = PolyApiException(httpx.Response(429))
            err.retry_after = "0.0125"
            c._http_client.cancel_order = Mock(side_effect=[err, {"not_canceled": {}}])
            command = SimpleNamespace(
                client_order_id=order.client_order_id, instrument_id=order.instrument_id
            )
            await LiveExecution._cancel_order(c, command)
            await flush()
            assert bucket.delay() == 0.0125 and c._trade_limits.orders.delay() == 0
            assert not r.store.intent(oid)["terminal"] and r.held_cash() == 1_000_000
            assert c._http_client.cancel_order.call_count == 1
            task = asyncio.create_task(c._execute_deferred_cancel(order, order.venue_order_id))
            await flush()
            assert not task.done() and c._http_client.cancel_order.call_count == 1
            clock.return_value = 12_500_000
            await asyncio.wait_for(task, 2)
            assert c._http_client.cancel_order.call_count == 2
            assert bucket.delay() == 0.0125 and not r._test_queue_errors

    asyncio.run(run())


def test_cancel_wait_drops_only_a_confirmed_terminal_identity(tmp_path):
    async def run():
        async with controlled_runtime(tmp_path / "terminal.sqlite") as r:
            oid, order = await prepared_order(r)
            c = r.client
            await accept(r, oid)
            bucket = c._trade_limits.cancels = WriteBucket(80, 1, lambda: 0)
            bucket.call(lambda: None)
            c._http_client.cancel_order = Mock()
            task = asyncio.create_task(c._execute_deferred_cancel(order, order.venue_order_id))
            await flush()
            assert not task.done()
            intent = r.store.intent(oid)
            intent["venue_terminal"] = True
            r.store.save_intent(oid, intent)
            await asyncio.wait_for(task, 2)
            c._http_client.cancel_order.assert_not_called()
            assert r.held_cash() == 1_000_000 and not r.store.intent(oid)["terminal"]

    asyncio.run(run())


def test_late_429_still_protects_next_worker_after_waiter_cancellation():
    from threading import Event

    async def run():
        clock = Mock(return_value=0)
        bucket = WriteBucket(40, 60, clock)
        entered, release, observed = Event(), Event(), Event()

        def operation():
            entered.set()
            assert release.wait(3)
            raise PolyApiException(httpx.Response(429))

        def worker():
            try:
                bucket.call(operation)
            except PolyApiException:
                observed.set()

        task = asyncio.create_task(asyncio.to_thread(worker))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            assert await asyncio.to_thread(observed.wait, 2)
            with pytest.raises(WriteDeferred):
                bucket.call(lambda: None)
            clock.return_value = 1_000_000_000
            assert not bucket.delay()
        finally:
            release.set()

    asyncio.run(run())
