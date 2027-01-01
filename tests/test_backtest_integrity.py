"""Regressions for strategy timing, native throttling and as-of TEST evidence."""

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime

import pytest
from nautilus_trader.model.events import OrderFilled
from test_backtest_credit_timing import markets, offer
from test_backtest_engine import (
    NS_PER_MS,
    START,
    ReplayClock,
    book,
    credit,
    delta,
    header,
    market,
    replay,
    settlement,
    tokens,
)

from pm_nautilus.backtest_engine import Replay
from pm_nautilus.redemption import RedemptionService
from pm_nautilus.strategy import Runtime
from pm_nautilus.test_runtime import create_runtime


def expensive(at=START):
    return book("2", at, bid=970_000, ask=980_000)


def test_native_submit_throttler_releases_at_its_deadline():
    # Use the native RiskEngine and the real 100/s limit, including a retry
    # just before expiry. Merely setting TestClock leaves the gate closed.
    metadata, books = [], []
    for i in range(101):
        for j, token in enumerate(tokens()):
            tid = str(i * 2 + j + 1)
            metadata.append(
                asdict(token)
                | {
                    "token_id": tid,
                    "market_id": f"market-{i}",
                    "event_id": f"event-{i}",
                    "condition_id": f"condition-{i}",
                }
            )
            books.append(book(tid) if not j else expensive() | {"tokenId": tid})
    result = replay(
        header(end=START + 1_000),
        market() | {"tokens": metadata},
        *books,
        book("201", START + 999),
        book("201", START + 1_000),
        starting_cash="101",
    )
    assert result["coverage"]["orderDeniedCount"] == 2
    assert result["coverage"]["submitRateDeniedCount"] == 2
    assert result["coverage"]["firstSubmitRateDeniedAtMs"] == START
    assert result["coverage"]["lastSubmitRateDeniedAtMs"] == START + 999
    assert len(result["fills"]) == 101
    assert result["fills"][-1]["tokenId"] == "201"
    assert result["fills"][-1]["atMs"] == START + 1_000
    assert result["summary"]["endingCash"] == "0"


def test_candidate_pacing_uses_quote_or_control_pass_and_never_delays_held_exits(monkeypatch):
    monkeypatch.setattr(Runtime, "CANDIDATE_BATCH_NS", 9_000_000_000)
    rows = (header(end=START + 5_000), market(), book("1"), expensive(), expensive(START + 999))
    paced = replay(*rows, candidate_batch_ns=1_000_000_000)
    assert paced["coverage"]["candidateBatchNs"] == 1_000_000_000
    assert paced["fills"][0]["atMs"] == START + 5_000
    active = replay(
        *rows,
        expensive(START + 1_000),
        delta("1", 1_001, 450_000, 50_000_000),
        candidate_batch_ns=1_000_000_000,
    )
    assert [(r["atMs"] - START, r["side"]) for r in active["fills"]] == [
        (1_000, "BUY"),
        (1_001, "SELL"),
    ]
    assert replay(*rows)["fills"][0]["atMs"] == START
    assert Runtime.CANDIDATE_BATCH_NS == 9_000_000_000


@pytest.mark.parametrize("interval", [-1, True, 10_000_000_001])
def test_invalid_candidate_window_fails_closed(interval):
    with pytest.raises(ValueError, match="候选批次间隔"):
        replay(header(), candidate_batch_ns=interval)


def test_ambiguous_archive_millisecond_skips_transient_price_but_ordered_tape_keeps_it():
    prefix = (market(), book("1", ask=80_000), expensive())
    cheap = {"tokenId": "1", "side": "SELL", "levels": [[20_000, 50_000_000]]}
    remove_bid = {"tokenId": "1", "side": "BUY", "levels": [[15_000, 0]]}
    split = [{"type": "delta", "atMs": START + 100, **c} for c in (cheap, remove_bid)]
    frame = {"type": "delta_batch", "atMs": START + 100, "changes": [cheap, remove_bid]}
    ordinary = header(end=START + 100)
    ambiguous = ordinary | {"evaluationPolicy": "end_of_millisecond"}
    assert replay(ordinary, *prefix, frame)["fills"] == []
    assert len(replay(ordinary, *prefix, *split)["fills"]) == 1
    for messages in (split, reversed(split)):
        result = replay(ambiguous, *prefix, *messages)
        assert result["coverage"]["evaluationPolicy"] == "end_of_millisecond"
        assert result["fills"] == []
    reliable = frame | {"changes": [cheap], "frameComplete": True}
    assert len(replay(ambiguous, *prefix, reliable, split[1])["fills"]) == 1
    with pytest.raises(ValueError, match="frameComplete"):
        replay(ambiguous, *prefix, reliable | {"frameComplete": 1})
    with pytest.raises(ValueError, match="评估时序"):
        replay(ordinary | {"evaluationPolicy": "unknown"}, *prefix)


def test_archive_flushes_before_credit_and_after_last_quote():
    prefix = (
        header(end=START + 6_000) | {"evaluationPolicy": "end_of_millisecond"},
        market() | {"tokens": [asdict(t) for t in markets()]},
        *(offer(str(i), cheap=i in (1, 3)) for i in range(1, 7)),
        settlement(1_000),
    )
    kwargs = {"starting_cash": "2", "preferences": {"maxBuyPriceCents": "5"}}
    receipt, opportunity = credit(6_000), offer("5", 6_000)
    before = replay(*prefix, opportunity, receipt, **kwargs)
    after = replay(*prefix, receipt, opportunity, **kwargs)
    assert [f["tokenId"] for f in before["fills"]] == ["1", "3", "1"]
    assert after["fills"][:-1] == before["fills"]
    assert after["fills"][-1]["tokenId"] == "5"


@pytest.mark.parametrize(
    "event",
    [
        book("1"),
        delta("1", 0, 50_000, 10_000_000),
        {"type": "delta_batch", "atMs": START, "changes": [delta("1", 0, 50_000, 10_000_000)]},
    ],
)
def test_venue_lead_is_limited_before_matching(event):
    with pytest.raises(ValueError, match="venueMs.*atMs"):
        replay(header(), market(), book("1"), event | {"venueMs": START + 1_001})


def test_allow_small_clock_skew_and_record_local_observation_time(monkeypatch):
    observed = []
    original = Replay._on_order

    def capture(self, event):
        if isinstance(event, OrderFilled):
            observed.append((event.info["pm_book_ns"], event.info["pm_book_observed_ns"]))
        original(self, event)

    monkeypatch.setattr(Replay, "_on_order", capture)
    result = replay(
        header(),
        market(),
        book("1") | {"venueMs": START + 1},
        expensive(),
        delta("1", 100, 450_000, 50_000_000) | {"venueMs": START + 1_100},
    )
    assert observed == [
        ((START + 1) * NS_PER_MS, START * NS_PER_MS),
        ((START + 1_100) * NS_PER_MS, (START + 100) * NS_PER_MS),
    ]
    assert result["coverage"]["venueLeadCount"] == 2
    assert result["coverage"]["maxVenueLeadMs"] == 1_000
    assert [row["atMs"] for row in result["fills"]] == [START, START + 100]


def test_disconnect_retains_last_accepted_venue_time_without_a_wall_clock_expiry():
    prefix = (
        header(),
        market(),
        book("1"),
        expensive(),
        delta("1", 10, 16_000, 100_000_000),
        {"type": "gap", "atMs": START + 500, "tokenIds": ["1"]},
        book("1", START + 1_000, bid=450_000, ask=460_000) | {"venueMs": START + 9},
    )
    stale = replay(*prefix)
    assert stale["coverage"]["ignoredSnapshotCount"] == 1
    assert stale["coverage"]["waitingSnapshotTokenCount"] == 1
    assert stale["summary"]["endingEquity"] is None
    assert [r["side"] for r in stale["fills"]] == ["BUY"]
    fresh = replay(
        *prefix, book("1", START + 2_000, bid=450_000, ask=460_000) | {"venueMs": START + 10}
    )
    assert fresh["coverage"]["waitingSnapshotTokenCount"] == 0
    assert fresh["fills"][-1]["atMs"] == START + 2_000
    assert fresh["fills"][-1]["side"] == "SELL"


@pytest.mark.parametrize(
    "fees", [{"enabled": True}, {"enabled": True, "rate": 40_000}, {"enabled": True, "exponent": 1}]
)
def test_enabled_fees_require_explicit_terms(fees):
    metadata = market()
    metadata["tokens"][0]["fees"] = fees
    with pytest.raises(ValueError, match="rate.*exponent"):
        replay(header(), metadata, book("1"), expensive())


def test_same_ms_title_changes_cannot_relabel_a_past_fill():
    original = market()
    original["tokens"][0]["question"] = "Original question"
    corrected = market()
    corrected["tokens"][0]["question"] = "Later description"
    rows = (header(), original, book("1"), expensive())
    result = replay(*rows, corrected, delta("1", 0, 450_000, 50_000_000))
    assert result["fills"][0] == replay(*rows)["fills"][0]
    assert [f["question"] for f in result["fills"]] == ["Original question", "Later description"]


@pytest.fixture
def checkpoint(tmp_path):
    def create(change):
        clock = ReplayClock()
        clock.set_time((START - 100) * NS_PER_MS)
        path = tmp_path / "test.sqlite"
        runtime = create_runtime(path, clock=clock)
        try:
            runtime.update_preferences({}, capital="1")
            runtime.add_tokens(tokens())
            runtime.start()
            for row in (book("1"), expensive()):
                runtime.book(row["tokenId"], row["bids"], row["asks"])
            assert runtime.cash() == 0
            change(runtime, clock)
        finally:
            runtime.close()
        return {"checkpoint": path, "checkpoint_at_ms": START}

    return create


@pytest.mark.parametrize("state", ["IDENTIFIED", "CONFIRMED"])
def test_mislabeled_checkpoint_cannot_inject_a_future_receivable(checkpoint, state):
    def change(runtime, clock):
        service = RedemptionService(runtime, None)
        if state == "IDENTIFIED":
            clock.set_time((START + 60_000) * NS_PER_MS)
        service.identify(tokens()[0], settlement(0)["payouts"])
        if state == "CONFIRMED":
            clock.set_time(START * NS_PER_MS + 1)
            asyncio.run(service.advance(runtime.business["claims"]["condition"]))

    args = checkpoint(change)
    with pytest.raises(ValueError, match="晚于回测起点的结算"):
        replay(header(), book("1"), credit(250), **args, allow_unverifiable_claims=True)


@pytest.mark.parametrize("passes", [0, 1, 2])
def test_undated_legacy_pending_claim_requires_explicit_authorization(checkpoint, passes):
    def change(runtime, clock):
        service = RedemptionService(runtime, None)
        service.identify(tokens()[0], settlement(0)["payouts"])
        claim = runtime.business["claims"]["condition"]
        for _ in range(passes):
            asyncio.run(service.advance(claim))
        claim.pop("identified_at_ns")
        claim.pop("confirmed_at_ns", None)
        runtime.store.put("business", runtime.business)

    args = checkpoint(change)
    before = args["checkpoint"].read_bytes()
    rows = (header(), book("1", ask=100_000))
    if passes == 2:
        result = replay(*rows, **args)
        assert result["coverage"]["unverifiableClaimCount"] == 0
    else:
        with pytest.raises(ValueError, match="旧应收缺少观测时间"):
            replay(*rows, **args)
        result = replay(*rows, credit(500), **args, allow_unverifiable_claims=True)
        assert result["coverage"]["unverifiableClaimCount"] == 1
        assert result["coverage"]["status"] == "partial"
    assert result["summary"]["endingCash"] == "50"
    assert args["checkpoint"].read_bytes() == before


@pytest.mark.parametrize("field", ["scan", "unsupported_tick", "book", "target", "intent", "stop"])
def test_other_future_checkpoint_evidence_is_rejected(checkpoint, field):
    def change(runtime, clock):
        future = START * NS_PER_MS + 1
        if field == "scan":
            scan_time = datetime.fromtimestamp(START / 1_000 + 1, tz=UTC)
            runtime.store.put("scan", {"lastScanAt": scan_time.isoformat()})
        elif field == "unsupported_tick":
            runtime.store.put("unsupported_tick_timestamps", {"1": future})
        elif field == "book":
            runtime.books["1"].timestamp = future
            runtime.checkpoint_book("1")
        elif field == "intent":
            oid, intent = next(iter(runtime.store.intents().items()))
            runtime.store.save_intent(oid, intent | {"created": future})
        else:
            if field == "target":
                next(iter(runtime.business["targets"].values()))["created"] = future
            else:
                next(iter(runtime.business["cycles"].values()))["stop"]["last_ns"] = future
            runtime.store.put("business", runtime.business)

    args = checkpoint(change)
    with pytest.raises(ValueError, match="晚于回测起点"):
        replay(header(), book("1"), **args)


def test_complete_frame_cannot_prematurely_release_a_different_partial_update():
    partial = delta("1", 100, 20_000, 50_000_000) | {"side": "SELL"}
    verified = {
        "type": "delta_batch",
        "frameComplete": True,
        "atMs": START + 100,
        "changes": [{"tokenId": "2", "side": "BUY", "levels": [[970_000, 100_000_000]]}],
    }
    result = replay(
        header(end=START + 100) | {"evaluationPolicy": "end_of_millisecond"},
        market(),
        book("1", ask=80_000),
        expensive(),
        partial,
        verified,
        delta("1", 100, 15_000, 0),
    )
    assert result["fills"] == []


@pytest.mark.parametrize("key", ["venueMs", "atMs"])
def test_change_cannot_bypass_the_clock_checks_of_its_parent_frame(key):
    change = delta("1", 0, 450_000, 50_000_000) | {key: START + 60_000}
    frame = {"type": "delta_batch", "atMs": START, "changes": [change]}
    with pytest.raises(ValueError, match="整帧一致"):
        replay(header(), market(), book("1"), expensive(), frame)


def test_timer_callback_can_schedule_another_before_the_next_quote(monkeypatch):
    observed = []
    original = Replay._start

    def start(self):
        original(self)
        clock = self.clock

        def first(event):
            observed.append(clock.timestamp_ns())
            clock.set_time_alert_ns(
                "second", event.ts_event + 10, lambda _: observed.append(clock.timestamp_ns())
            )

        clock.set_time_alert_ns("first", START * NS_PER_MS + 5, first)

    monkeypatch.setattr(Replay, "_start", start)
    replay(header(end=START + 1), market(), book("1", START + 1))
    assert observed == [START * NS_PER_MS + 5, START * NS_PER_MS + 15]


def tick_change(at, size=10_000, **extra):
    return {"type": "tick", "tokenId": "1", "atMs": START + at, "tick": size, **extra}


def grid_quote(at, venue):
    return book("1", START + at, bid=10_000, ask=20_000) | {"venueMs": START + venue}


@pytest.mark.parametrize("via_metadata", [False, True])
def test_tick_change_requires_strictly_later_snapshot_and_all_nonempty_levels_on_grid(via_metadata):
    change = tick_change(100)
    if via_metadata:
        change = market(START + 100)
        change["tokens"][0]["tick"] = 10_000
    prefix = (
        header(end=START + 500),
        market(),
        book("1", ask=80_000),
        expensive(),
        change,
        grid_quote(150, 50),
        grid_quote(151, 100),
        grid_quote(152, 101) | {"bids": [[10_000, 100_000_000], [9_000, 1]]},
        grid_quote(153, 102) | {"asks": [[20_000, 50_000_000], [21_000, 1]]},
        delta("1", 154, 10_000, 100_000_000),
    )
    stale = replay(*prefix)
    assert stale["fills"] == []
    assert stale["coverage"]["ignoredSnapshotCount"] == 4
    assert stale["coverage"]["ignoredDeltaCount"] == 1
    assert stale["coverage"]["waitingSnapshotTokenCount"] == 1
    valid = grid_quote(155, 104)
    valid["bids"].append([9_000, 0])
    fresh = replay(*prefix, valid)
    assert [f["atMs"] for f in fresh["fills"]] == [START + 155]
    assert fresh["coverage"]["waitingSnapshotTokenCount"] == 0


def test_delayed_tick_cannot_release_quarantine_or_change_a_newer_grid():
    result = replay(
        header(end=START + 500),
        market(),
        book("1", ask=80_000),
        expensive(),
        tick_change(100, 2_500),
        tick_change(120, venueMs=START + 90),
        tick_change(130, venueMs=START + 100),
        tick_change(140, oldTick=1_000),
        grid_quote(150, 150),
        tick_change(200, venueMs=START + 175, oldTick=2_500),
        tick_change(220, 1_000, venueMs=START + 170),
        book("1", START + 230) | {"venueMs": START + 180},
        grid_quote(240, 181),
        tick_change(250),  # A duplicate control keeps the valid book ready.
        delta("1", 251, 450_000, 50_000_000),
    )
    assert result["coverage"]["ignoredTickCount"] == 4
    assert result["coverage"]["ignoredSnapshotCount"] == 2
    assert [(r["atMs"] - START, r["side"]) for r in result["fills"]] == [
        (240, "BUY"),
        (251, "SELL"),
    ]
