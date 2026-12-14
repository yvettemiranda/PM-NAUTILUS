"""Malformed controlled REST responses must never release an owned order."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from nautilus_trader.model.identifiers import ClientOrderId

from test_live_recovery import accept, controlled_runtime, flush, fund, token, venue_trade


COMPLETE_TERMINAL = {
    "id": "venue-1",
    "asset_id": "1",
    "associate_trades": [],
    "size_matched": "0",
    "status": "CANCELED",
}


@pytest.mark.parametrize(
    "change",
    [
        {"id": "another-order"},
        {"asset_id": "another-token"},
        {"size_matched": "-1"},
        {"size_matched": "NaN"},
        {"size_matched": "0.0000001"},
        {"size_matched": 0},
        {"associate_trades": "trade-id"},
        {"associate_trades": [None]},
        {"status": "UNKNOWN"},
        {"id": None},
        {"size_matched": None},
        {"associate_trades": "__absent__"},
    ],
)
def test_incomplete_or_mismatched_terminal_cannot_release_reservation(tmp_path, change):
    async def run():
        async with controlled_runtime(tmp_path / "malformed-order.sqlite") as runtime:
            await fund(runtime)
            t = token(runtime)
            runtime.add_tokens([t])
            oid = runtime.submit(t, "BUY", 10_000_000, 990_000, cash=1_000_000)
            await flush()
            await accept(runtime, oid)
            response = COMPLETE_TERMINAL | change
            for key, value in list(response.items()):
                if value is None or value == "__absent__":
                    response.pop(key)
            client = runtime.client
            client._http_client.get_trades = Mock(return_value=[])
            client._http_client.get_order = Mock(return_value=response)
            client._update_account_state = AsyncMock()
            with pytest.raises(ValueError, match="订单查询"):
                await client.sync_owned()
            await flush()
            intent = runtime.store.intent(oid)
            assert not intent["terminal"] and not intent.get("verified_terminal")
            assert runtime.held_cash() == 1_000_000
            assert runtime.active_intents(t.event_id)
            assert not runtime.native.cache.order(ClientOrderId(oid)).is_closed
            client._update_account_state.assert_not_awaited()
            assert not runtime._test_queue_errors

    asyncio.run(run())


@pytest.mark.parametrize("trades", [[], None, ["awaiting-trade"]])
@pytest.mark.parametrize("status", ["CANCELED", "CANCELED_MARKET_RESOLVED"])
def test_complete_zero_terminal_or_unconfirmed_match_uses_venue_facts(tmp_path, trades, status):
    async def run():
        async with controlled_runtime(tmp_path / "complete-order.sqlite") as runtime:
            await fund(runtime)
            t = token(runtime)
            runtime.add_tokens([t])
            oid = runtime.submit(t, "BUY", 10_000_000, 990_000, cash=1_000_000)
            await flush()
            await accept(runtime, oid)
            response = COMPLETE_TERMINAL | {
                "associate_trades": trades,
                "size_matched": "10" if trades else "0",
                "status": status,
            }
            client = runtime.client
            client._http_client.get_trades = Mock(return_value=[])
            client._http_client.get_order = Mock(return_value=response)
            client._update_account_state = AsyncMock()
            await client.sync_owned()
            await flush()
            intent = runtime.store.intent(oid)
            assert intent["terminal"] is (not bool(trades))
            assert runtime.held_cash() == (1_000_000 if trades else 0)
            assert not runtime._test_queue_errors

    asyncio.run(run())


async def nex_order(runtime):
    await fund(runtime)
    t = token(runtime)
    runtime.add_tokens([t])
    oid = runtime.submit(t, "BUY", 10_000_000, 990_000, cash=1_000_000)
    await flush()
    await accept(runtime, oid)
    client = runtime.client
    client._http_client.get_trades = Mock(return_value=[])
    client._http_client.get_order = Mock(
        return_value={
            "id": "venue-1",
            "asset_id": t.token_id,
            "market": t.condition_id,
            "side": "BUY",
            "size_matched": "0",
            "status": "CANCELED",
        }
    )
    client._update_account_state = AsyncMock()
    return oid, t, client._http_client


@pytest.mark.parametrize(
    "change",
    [
        {"market": None},
        {"market": "other"},
        {"side": None},
        {"side": "SELL"},
        {"asset_id": None},
        {"asset_id": "other"},
        {"id": None},
        {"id": "other"},
        {"status": None},
        {"status": "MATCHED"},
        {"status": "FILLED"},
        {"size_matched": None},
        {"size_matched": "1e-8"},
        {"size_matched": "0.0000001"},
        {"size_matched": "0.0000000000000000000000000000000001"},
        {"size_matched": -1},
    ],
)
def test_nex_omitted_associations_still_require_complete_evidence(tmp_path, change):
    async def run():
        async with controlled_runtime(tmp_path / "nex-incomplete.sqlite") as r:
            oid, _, http = await nex_order(r)
            result = http.get_order.return_value | change
            http.get_order.return_value = {k: v for k, v in result.items() if v is not None}
            with pytest.raises(ValueError, match="订单查询"):
                await r.client.sync_owned()
            assert not r.store.intent(oid)["terminal"]
            assert not r.store.intent(oid).get("verified_terminal")
            assert r.held_cash() == 1_000_000
            assert not r._test_queue_errors

    asyncio.run(run())


def test_nex_confirmed_zero_cancel_requires_successful_trade_poll(tmp_path):
    async def run():
        async with controlled_runtime(tmp_path / "nex-zero.sqlite") as r:
            oid, _, http = await nex_order(r)
            http.get_trades.side_effect = TimeoutError("controlled trade query")
            with pytest.raises(TimeoutError):
                await r.client.sync_owned()
            http.get_order.assert_not_called()
            assert not r.store.intent(oid)["terminal"] and r.held_cash() == 1_000_000
            http.get_trades.side_effect = None
            await r.client.sync_owned()
            await flush()
            assert r.store.intent(oid)["terminal"] and r.held_cash() == 0
            assert not r.store.order_fills(oid) and not r._test_queue_errors

    asyncio.run(run())


@pytest.mark.parametrize("initial", ["MATCHED", "FAILED"])
def test_nex_waits_for_failed_or_pending_then_reconfirms_once(tmp_path, initial):
    async def run():
        async with controlled_runtime(tmp_path / "nex-reconfirm.sqlite") as r:
            oid, t, http = await nex_order(r)
            trade = venue_trade(t).to_dict()
            http.get_order.return_value.update(status="MATCHED", size_matched="10")
            http.get_trades.return_value = [trade | {"status": initial}]
            await r.client.sync_owned()
            assert not r.store.order_fills(oid)
            assert not r.store.intent(oid)["terminal"] and r.held_cash() == 1_000_000
            # A later mixed-format response must not reinterpret FAILED as final.
            http.get_order.return_value["associate_trades"] = [trade["id"]]
            http.get_trades.return_value = []
            await r.client.sync_owned()
            assert not r.store.intent(oid)["terminal"] and r.held_cash() == 1_000_000
            del http.get_order.return_value["associate_trades"]
            http.get_trades.return_value = [
                trade,
                trade | {"transaction_hash": "0x" + "d" * 64},
                trade | {"status": "MATCHED"},
            ]
            await r.client.sync_owned()
            await flush()
            assert r.store.intent(oid)["terminal"]
            assert len(r.store.order_fills(oid)) == 1
            assert r.business["cycles"][t.event_id]["quantity"] == 10_000_000
            assert not r._test_queue_errors

    asyncio.run(run())


@pytest.mark.parametrize("matched", ["3", "5", "0"])
def test_nex_partial_requires_exact_trade_and_journal_amount(tmp_path, matched):
    async def run():
        async with controlled_runtime(tmp_path / "nex-partial.sqlite") as r:
            oid, t, http = await nex_order(r)
            trade = venue_trade(t).to_dict() | {"size": "4"}
            http.get_trades.return_value = [trade]
            http.get_order.return_value.update(
                status="MATCHED" if matched != "0" else "CANCELED", size_matched=matched
            )
            await r.client.sync_owned()
            await flush()
            assert len(r.store.order_fills(oid)) == 1
            assert not r.store.intent(oid)["terminal"]
            # A stale or incomplete REST poll still can't verify a WS/journal fill.
            http.get_order.return_value.update(status="MATCHED", size_matched="4")
            http.get_trades.return_value = []
            await r.client.sync_owned()
            assert not r.store.intent(oid)["terminal"]
            http.get_trades.return_value = [trade | {"size": "3"}]
            await r.client.sync_owned()
            assert not r.store.intent(oid)["terminal"]
            http.get_trades.return_value = [trade]
            await r.client.sync_owned()
            await flush()
            assert r.store.intent(oid)["terminal"]
            assert r.business["cycles"][t.event_id]["quantity"] == 4_000_000
            assert not r._test_queue_errors

    asyncio.run(run())


def test_nex_multiple_groups_and_same_id_quantity_conflict(tmp_path):
    async def run():
        async with controlled_runtime(tmp_path / "nex-split.sqlite") as r:
            oid, t, http = await nex_order(r)
            trade = venue_trade(t).to_dict()
            first = trade | {"id": "a", "size": "4"}
            second = trade | {"id": "b", "size": "6"}
            http.get_order.return_value.update(status="MATCHED", size_matched="10")
            http.get_trades.return_value = [first, first | {"size": "3"}]
            with pytest.raises(ValueError, match="成交查询身份或数量"):
                await r.client.sync_owned()
            await flush()
            assert not r.store.intent(oid)["terminal"]
            http.get_trades.return_value = [first, second | {"status": "FAILED"}]
            await r.client.sync_owned()
            assert not r.store.intent(oid)["terminal"]
            http.get_trades.return_value = [second, first]
            await r.client.sync_owned()
            await flush()
            assert r.store.intent(oid)["terminal"]
            assert len(r.store.order_fills(oid)) == 2
            assert r.business["cycles"][t.event_id]["quantity"] == 10_000_000
            assert not r._test_queue_errors

    asyncio.run(run())


def test_nex_trade_poll_must_cover_this_order(tmp_path):
    async def run():
        async with controlled_runtime(tmp_path / "nex-poll-coverage.sqlite") as r:
            oid, _, http = await nex_order(r)
            r.client._apply_owned_order_result(oid, "venue-1", http.get_order.return_value)
            assert not r.store.intent(oid)["terminal"]
            assert not r.store.intent(oid).get("verified_terminal")
            assert r.held_cash() == 1_000_000
            await r.client.sync_owned()
            await flush()
            assert r.store.intent(oid)["terminal"] and r.held_cash() == 0
            assert not r._test_queue_errors

    asyncio.run(run())


def test_nex_owned_order_notification_only_wakes_rest_once(tmp_path):
    async def run():
        async with controlled_runtime(tmp_path / "nex-wakeup.sqlite") as r:
            oid, t, http = await nex_order(r)
            client = r.client
            client._reconcile_requested.clear()
            notice = http.get_order.return_value | {
                "event_type": "order",
                "type": "CANCELLATION",
                "status": "MATCHED",
                "size_matched": "10",
            }
            for change in ({"id": "other"}, {"market": "other"}, {"side": "SELL"}):
                client._handle_ws_message(json.dumps(notice | change).encode())
                assert not client._reconcile_requested.is_set()
            client._handle_ws_message(json.dumps(notice).encode())
            assert client._reconcile_requested.is_set()
            client._reconcile_requested.clear()
            client._handle_ws_message(json.dumps(notice).encode())
            assert not client._reconcile_requested.is_set()
            assert r.held_cash() == 1_000_000 and not r.store.intent(oid)["terminal"]
            assert not r.store.order_fills(oid) and not r.business["cycles"]
            http.get_order.assert_not_called()
            http.get_trades.assert_not_called()
            # Real trade messages still use the native decoder.
            client._handle_ws_message(json.dumps(venue_trade(t, websocket=True).to_dict()).encode())
            await flush()
            assert len(r.store.order_fills(oid)) == 1
            assert not r.store.intent(oid)["terminal"]
            assert not r._test_queue_errors

    asyncio.run(run())
