"""Protocol identity is independent of the strategy and the CLOB SDK version."""

import asyncio
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import msgspec
import pytest

from pm_nautilus.capture_feed import MarketCapture
from pm_nautilus.config import Preferences, micros
from pm_nautilus.live import LiveExecution
from pm_nautilus.market import (
    MarketService,
    PublicMarketHub,
    UnverifiedResolution,
    normalize,
    resolution,
)
from pm_nautilus.market_availability import market_state
from pm_nautilus.order_terms import normalize_sell
from pm_nautilus.redemption import RedemptionService
from pm_nautilus.rules import Fees, plan_buy
from pm_nautilus.service_freshness import freshness_view
from pm_nautilus.store import Store
from pm_nautilus.strategy import Runtime
from test_backtest_engine import START, book, header, replay, tokens
from test_market import category_response, event
from test_runtime import setup


def dual(version="v2", **changes):
    data = event(11)
    data["markets"][0].update(
        version=version,
        # Deliberately disagree. Only the protocol's own field is authoritative.
        positionIds=["40", "41"],
        clobTokenIds='["30", "31"]',
        outcomes='["Yes", "No"]',
        resolutionStatus="active" if version == "v2" else None,
        tradingEligible=True,
        feesEnabled=True,
        feeSchedule={"rate": 0.05, "exponent": 1, "takerOnly": True},
    )
    data["markets"][0].update(changes)
    return data


@pytest.mark.parametrize("version,ids", [("v1", ["30", "31"]), ("v2", ["40", "41"])])
def test_discovery_uses_one_protocol_for_both_outcomes_and_fees(version, ids):
    data = dual(version)
    counters = {}
    pair = normalize(data, include_v2=True, counters=counters)
    assert counters == {f"ACCEPTED_{version.upper()}": 1}
    assert [(t.token_id, t.direction) for t in pair] == list(zip(ids, ["Yes", "No"], strict=True))
    assert all(t.protocol_version == version and t.fees == Fees(True, 50_000, 1) for t in pair)
    assert pair[0].fees.fee(50_000_000, 20_000) == 49_000
    assert market_state(data["markets"][0], pair[1], pair) == "open"
    assert normalize(data) == (pair if version == "v1" else [])


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"version": "v3"}, "UNSUPPORTED_VERSION"),
        ({"version": None}, "UNSUPPORTED_VERSION"),
        ({"positionIds": None}, "INVALID_IDENTITY"),
        ({"positionIds": '["40","41"]'}, "INVALID_IDENTITY"),
        ({"positionIds": ["40", "40"]}, "INVALID_IDENTITY"),
        ({"positionIds": ["40", 41]}, "INVALID_IDENTITY"),
        ({"positionIds": ["40", "041"]}, "INVALID_IDENTITY"),
        ({"positionIds": ["40", str(2**256)]}, "INVALID_IDENTITY"),
        ({"outcomes": ["Yes", "Yes"]}, "INVALID_IDENTITY"),
        ({"outcomes": ["Yes"]}, "INVALID_IDENTITY"),
        ({"tradingEligible": False}, "INACTIVE"),
        ({"resolutionStatus": "inactive"}, "INACTIVE"),
        ({"resolutionStatus": "resolved"}, "INACTIVE"),
        ({"feeSchedule": None}, "INVALID_FEES"),
        ({"feeSchedule": {"rate": "bad", "exponent": 1}}, "INVALID_FEES"),
        ({"feeSchedule": {"rate": "0.0000001", "exponent": 1}}, "INVALID_FEES"),
        ({"orderPriceMinTickSize": "0.0010001"}, "UNSUPPORTED_TICK"),
        ({"orderMinSize": "bad"}, "INVALID_MINIMUM"),
    ],
)
def test_incomplete_v2_never_falls_back_to_valid_ctf_ids(changes, reason):
    counters = {}
    assert not normalize(dual(**changes), include_v2=True, counters=counters)
    assert counters == {reason: 1}


def test_only_legacy_archives_accept_unversioned_ctf_markets():
    data = event()
    data["markets"][0].pop("version")
    assert not normalize(data, include_v2=True)
    pair = normalize(data, allow_legacy_ctf=True)
    assert len(pair) == 2 and all(t.protocol_version == "v1" for t in pair)
    data["markets"][0]["positionIds"] = ["40", "41"]
    assert not normalize(data, allow_legacy_ctf=True, include_v2=True)


def test_observed_v2_depth_retains_six_places_without_relaxing_sell_order_precision():
    token = normalize(dual(), include_v2=True)[1]
    depth = micros("14.012345")
    fills = plan_buy(
        [(20_000, depth)], 2_000_000, 20_000, token.min_size, token.fees, token.tick, Preferences()
    )
    assert len(fills) == 1 and fills[0].net == 14_012_345
    assert fills[0].fee == token.fees.fee(depth, 20_000)
    terms = normalize_sell(fills[0].net, 100_000, token.tick, token.min_size)
    assert terms.quantity == 14_010_000


@pytest.mark.parametrize("shared", [False, True])
def test_market_scan_and_shared_catalog_publish_only_in_test(tmp_path, shared):
    async def run():
        def respond(request):
            return category_response(request) or httpx.Response(200, json={"events": [dual()]})

        transport = httpx.MockTransport(respond)
        runtime, _, _ = setup(tmp_path)
        hub = PublicMarketHub(transport=transport) if shared else None
        market = MarketService(runtime, transport=transport, hub=hub)
        source = hub or market
        source.sync_subscriptions = AsyncMock()
        try:
            await market.scan()
            assert market.scan_status["lastError"] is None
            assert {tid for tid, t in runtime.tokens.items() if t.open} == {"40", "41"}
            assert all(
                t.protocol_version == "v2" for t in runtime.store.tokens(active_only=True).values()
            )
            assert market.scan_status["discoveryCounts"] == {"ACCEPTED_V2": 1}
            if hub:
                # Simulate a second consumer of the same completed public scan.
                live = SimpleNamespace(
                    mode="LIVE",
                    tokens={},
                    store=runtime.store,
                    add_tokens=lambda items, _tags: live.tokens.update(
                        (t.token_id, t) for t in items
                    ),
                    drain=lambda: None,
                )
                consumer = MarketService(live, hub=hub)
                try:
                    hub.apply_discovery(consumer)
                    assert not live.tokens
                    assert consumer.scan_status["discoveryCounts"] == {"V2_DISABLED": 1}
                    assert market.scan_status["discoveryCounts"] == {"ACCEPTED_V2": 1}
                    assert hub.consumer_versions[consumer] == hub.discovery_version
                finally:
                    await consumer.close()
        finally:
            await market.close()
            if hub:
                await hub.close()
            runtime.close()

    asyncio.run(run())


def test_live_rejects_v2_storage_signing_submit_and_redemption(tmp_path):
    t = normalize(dual(), include_v2=True)[0]
    store = Store(tmp_path / "live.sqlite", mode="LIVE")
    try:
        runtime = SimpleNamespace(mode="LIVE", tokens={}, store=store)
        with pytest.raises(ValueError, match="TEST"):
            Runtime.add_tokens(runtime, [t])
        assert not runtime.tokens
        with pytest.raises(ValueError, match="TEST"):
            Runtime.submit(runtime, t, "BUY", 1_000_000, 10_000)
        with pytest.raises(ValueError, match="TEST"):
            asyncio.run(LiveExecution._ensure_signing_metadata(None, t))
        with pytest.raises(ValueError, match="TEST"):
            RedemptionService(runtime, None).identify(t, {"40": 0, "41": 1_000_000})
        with pytest.raises(ValueError, match="TEST"):
            store.save_token(t)
        store.db.execute(
            "INSERT INTO tokens VALUES(?,?)", (t.token_id, Store.encode_token_payload(asdict(t)))
        )
        with pytest.raises(ValueError, match="TEST"):
            store.tokens()
    finally:
        store.close()


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_resolution_requires_the_correct_final_status_and_two_verified_prices(version):
    data = dual(version, closed=False)
    pair = normalize(data, include_v2=True)
    token = pair[1]
    final, other = ("resolutionStatus", "umaResolutionStatus")
    if version == "v1":
        final, other = other, final
    raw = data["markets"][0] | {
        "closed": True,
        other: "resolved",
        "outcomePrices": '["0.64","0.36"]',
    }
    assert resolution(raw, token) is None
    if version == "v2":
        with pytest.raises(UnverifiedResolution):
            resolution(raw | {"resolutionStatus": None}, token)
    raw[final] = "resolved"
    assert resolution(raw, token, known_tokens=pair) == {
        pair[0].token_id: 640_000,
        token.token_id: 360_000,
    }
    assert resolution(raw | {"outcomePrices": ["1", "0"]}, token)[token.token_id] == 0
    with pytest.raises(ValueError):
        resolution(raw, token, mode="LIVE")
    for change in (
        {"closed": False},
        {"outcomes": ["No", "Yes"]},
        {"outcomePrices": []},
        {"outcomePrices": ["0.75", "0.35"]},
        {"outcomePrices": ["1.01", "-0.01"]},
        {"outcomePrices": ["0.1234567", "0.8765433"]},
        {"outcomePrices": "[0.99999999999999999999,0]"},
        {"outcomePrices": [False, True]},
        {"outcomePrices": ["NaN", "0"]},
        {"positionIds" if version == "v2" else "clobTokenIds": ["99", token.token_id]},
    ):
        with pytest.raises(UnverifiedResolution):
            resolution(raw | change, token, known_tokens=pair)


def test_unverified_v2_is_reported_then_confirmed_and_credited_once_across_restart(tmp_path):
    runtime, clock, legacy = setup(tmp_path)
    item = replace(
        legacy,
        token_id="41",
        direction="No",
        protocol_version="v2",
        event_id="next-event",
        market_id="next-market",
        condition_id="next-condition",
    )
    yes = replace(item, token_id="40", direction="Yes")
    runtime.add_tokens([replace(legacy, open=False), yes, item])
    runtime.book("41", [(15_000, 100_000_000)], [(20_000, 50_000_000)])
    runtime.book("40", [(970_000, 100_000_000)], [(980_000, 50_000_000)])
    runtime.start()
    runtime.pause()
    raw = dual(
        id=item.market_id, conditionId=item.condition_id, closed=True, resolutionStatus="resolved"
    )["markets"][0]
    market = SimpleNamespace(get=AsyncMock(return_value=raw))
    service = RedemptionService(runtime, market)
    try:
        assert runtime.cash() == 99_000_000
        asyncio.run(service.run_once())
        assert market.resolution_status["error"] == "UnverifiedResolution"
        assert freshness_view(market.resolution_status)["error"] == "UnverifiedResolution"
        assert runtime.store.get("settlement_error") == "UnverifiedResolution"
        assert not runtime.business["claims"] and runtime.cash() == 99_000_000
        raw["outcomePrices"] = ["0.64", "0.36"]
        asyncio.run(service.run_once())
        assert runtime.store.get("settlement_error") is None
        claim = runtime.business["claims"][item.condition_id]
        assert claim["state"] == "CONFIRMED" and claim["protocol_version"] == "v2"
        assert runtime.cash() == 99_000_000
    finally:
        runtime.close()
    runtime = Runtime(tmp_path / "test.sqlite", clock=clock)
    try:
        assert runtime.tokens[item.token_id] == item
        assert runtime.store.tokens()[legacy.token_id].protocol_version == "v1"
        service = RedemptionService(runtime, market)
        asyncio.run(service.run_once())
        asyncio.run(service.run_once())
        assert runtime.business["claims"][item.condition_id]["state"] == "CREDITED"
        assert runtime.cash() == 99_000_000 + 50 * 360_000
        assert runtime.validate()["ok"]
    finally:
        runtime.close()


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_capture_and_replay_keep_protocol_bound_fractional_settlement(version):
    pair = [replace(t, protocol_version=version) for t in tokens()]
    rows = []
    runtime = SimpleNamespace(tokens={t.token_id: t for t in pair}, faulted=False, official_tags=[])
    recorder = SimpleNamespace(epoch=0, submit_many=lambda payload: rows.extend(payload) or True)
    capture = MarketCapture(runtime, recorder)
    capture.active, capture.needs_baseline = True, False
    capture.at_ms = lambda: START + 60_001
    capture.settlement(pair[0], {"1": 640_000, "2": 360_000})
    metadata, payout = msgspec.json.decode(msgspec.json.encode(rows))
    metadata["atMs"] = START
    assert all(t["protocol_version"] == version for t in metadata["tokens"])
    assert payout["protocolVersion"] == version
    feed = [header(), metadata, book("1"), book("2", bid=970_000, ask=980_000)]
    assert replay(*feed, payout)["summary"]["endingCash"] == "32"
    with pytest.raises(ValueError):
        replay(*feed, payout | {"protocolVersion": "v1" if version == "v2" else "v2"})
