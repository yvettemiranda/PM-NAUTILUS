import asyncio
import gzip
import hashlib
import json
from dataclasses import asdict

import pytest
from nautilus_trader.common.component import TestClock as ReplayClock

from pm_nautilus.backtest_cli import main as run_cli
from pm_nautilus.backtest_engine import NS_PER_MS, run_backtest
from pm_nautilus.config import Preferences
from pm_nautilus.redemption import RedemptionService
from pm_nautilus.rules import Fees, Token
from pm_nautilus.test_runtime import create_runtime


START = 1_790_000_000_000
DAY_NS = 86_400_000_000_000
END = START + 180_000


def tokens():
    return [
        Token(
            str(i),
            "event",
            "market",
            "condition",
            label,
            2,
            False,
            START * NS_PER_MS - DAY_NS,
            START * NS_PER_MS + 9 * DAY_NS,
            Fees(False),
            5_000_000,
            1_000,
        )
        for i, label in [(1, "Yes"), (2, "No")]
    ]


def header(start=START, end=END):
    return {
        "type": "header",
        "version": 1,
        "source": "archived fixture",
        "coverage": "scoped",
        "startMs": start,
        "endMs": end,
    }


def market(at=START):
    return {"type": "market", "atMs": at, "tokens": [asdict(token) for token in tokens()]}


def book(token, at=START, bid=15_000, ask=20_000):
    return {
        "type": "book",
        "atMs": at,
        "tokenId": token,
        "bids": [[bid, 100_000_000]],
        "asks": [[ask, 50_000_000]],
    }


def delta(token, elapsed, price, quantity):
    return {
        "type": "delta",
        "atMs": START + elapsed,
        "tokenId": token,
        "side": "BUY",
        "levels": [[price, quantity]],
    }


def settlement(elapsed):
    return {
        "type": "settlement",
        "atMs": START + elapsed,
        "conditionId": "condition",
        "payouts": {"1": 1_000_000, "2": 0},
    }


def credit(elapsed, version="v1"):
    return {
        "type": "settlement_credit",
        "atMs": START + elapsed,
        "conditionId": "condition",
        "protocolVersion": version,
        "tokenId": "1",
    }


def replay(*rows, **kwargs):
    request = dict(preferences={}, starting_cash="1") | kwargs
    return run_backtest(map(json.dumps, rows), **request)


def test_historical_depth_replay_reuses_fill_rules_and_shadows_consumed_depth():
    rows = (
        header(),
        market(),
        book("1"),
        book("2", bid=970_000, ask=980_000),
        delta("1", 1_000, 450_000, 27_000_000),
        delta("1", 10_000, 450_000, 27_000_000),
        delta("1", 20_000, 450_000, 67_000_000),
    )
    result = replay(*rows)
    assert [(r["atMs"], r["side"], r["price"], r["quantity"]) for r in result["fills"]] == [
        (START, "BUY", "0.02", "50"),
        (START + 1_000, "SELL", "0.45", "27"),
        (START + 20_000, "SELL", "0.45", "23"),
    ]
    assert result["summary"]["endingCash"] == "22.5"
    assert result["coverage"]["status"] == "scoped"
    assert result["coverage"]["bookTokenCount"] == 2
    assert replay(*rows) == result
    tighter = replay(*rows, preferences={"maxBuyPriceCents": "1.9"})
    assert tighter["fills"] == []
    assert tighter["summary"]["endingCash"] == "1"


def test_gap_marks_unpriced_points_and_requires_new_snapshot():
    rows = (
        header(),
        market(),
        book("1"),
        book("2", bid=970_000, ask=980_000),
        {"type": "gap", "atMs": START + 1_000, "tokenIds": ["1"]},
        delta("1", 2_000, 450_000, 27_000_000),
        book("1", START + 61_000, bid=450_000, ask=500_000),
    )
    result = replay(*rows)
    assert result["coverage"]["status"] == "partial"
    assert result["coverage"]["ignoredDeltaCount"] == 1
    point = next(item for item in result["equity"] if item["atMs"] == START + 60_000)
    assert point["total"] is None and point["missingMarkCount"] == 1
    assert result["fills"][-1]["atMs"] == START + 61_000
    assert result["fills"][-1]["side"] == "SELL"


def test_settlement_credits_at_observed_time_even_between_control_ticks():
    result = replay(
        header(),
        market(),
        book("1"),
        book("2", bid=970_000, ask=980_000),
        settlement(60_001),
        credit(66_007),
    )
    assert result["coverage"]["status"] == "scoped"
    assert result["fills"][-1]["kind"] == "SETTLEMENT"
    assert result["fills"][-1]["atMs"] == START + 66_007
    assert result["fills"][-1]["quantity"] == "50"
    assert result["summary"]["endingCash"] == "50"
    assert result["equity"][1]["cash"] == "0"


def test_warmup_does_not_buy_before_start_and_drops_late_records():
    result = replay(
        header(START - 120_000),
        market(START - 120_000),
        book("1", START - 119_000),
        book("2", START - 119_000, bid=970_000, ask=980_000),
        delta("1", 20_000, 450_000, 100_000_000),
        start_ms=START,
        end_ms=START + 10_000,
    )
    assert result["startMs"] == START
    assert result["summary"]["fillCount"] == 1
    assert result["fills"][0]["atMs"] == START


def test_bad_observation_order_and_missing_scope_do_not_produce_a_curve():
    with pytest.raises(ValueError, match="第 4 行.*观测时间"):
        replay(header(), market(), book("1", START + 1), book("2"))
    with pytest.raises(ValueError, match="没有可重建的历史盘口"):
        replay(header(), market())
    with pytest.raises(ValueError, match="合约"):
        replay(header(), book("1"), market())


def test_checkpoint_replays_open_position_in_scratch_and_rejects_lookahead(tmp_path):
    ledger = tmp_path / "exported-state.sqlite"
    clock = ReplayClock()
    clock.set_time((START - 30_000) * NS_PER_MS)
    runtime = create_runtime(ledger, clock=clock)
    try:
        runtime.update_preferences({}, capital="1")
        runtime.add_tokens(tokens())
        runtime.start()
        for tid, bid, ask in [("1", 15_000, 20_000), ("2", 970_000, 980_000)]:
            runtime.book(tid, [(bid, 100_000_000)], [(ask, 50_000_000)])
        assert runtime.cash() == 0
    finally:
        runtime.close()
    initial_sha = hashlib.sha256(ledger.read_bytes()).digest()
    report = replay(
        header(),
        book("1", bid=450_000, ask=460_000),
        book("2", bid=530_000, ask=540_000),
        checkpoint=ledger,
        checkpoint_at_ms=START,
        workspace=tmp_path,
    )
    assert report["coverage"]["checkpointAtMs"] == START
    assert report["coverage"]["emptyStartingPositions"] is False
    assert report["summary"]["startingPositionCount"] == 1
    assert report["startingCash"] == "0"
    assert [f["side"] for f in report["fills"]] == ["SELL"]
    assert report["summary"]["endingCash"] == "22.5"
    assert hashlib.sha256(ledger.read_bytes()).digest() == initial_sha
    assert list(tmp_path.iterdir()) == [ledger]
    earlier = START - 60_000
    with pytest.raises(ValueError, match="晚于回测起点"):
        replay(header(earlier), checkpoint=ledger, checkpoint_at_ms=earlier)
    with pytest.raises(ValueError, match="原始参数"):
        replay(
            header(),
            checkpoint=ledger,
            checkpoint_at_ms=START,
            preferences={"maxBuyPriceCents": "1.9"},
        )


@pytest.mark.parametrize("compressed", [False, True])
def test_cli_reads_one_independent_dataset_by_content(tmp_path, compressed):
    source, config, output = (tmp_path / name for name in ("input", "profile", "output"))
    config.write_text(Preferences().model_dump_json(), encoding="utf-8")
    batch = {
        "type": "delta_batch",
        "atMs": START + 2_000,
        "changes": [{"tokenId": "1", "side": "BUY", "levels": [[450_000, 50_000_000]]}],
    }
    data = "\n".join(
        map(json.dumps, [header(), market(), book("1"), book("2", bid=970_000, ask=980_000), batch])
    ).encode()
    source.write_bytes(gzip.compress(data) if compressed else data)
    # This fixture covers the legacy per-event path (no service batching).
    run_cli(
        [
            str(source),
            str(output),
            "--preferences",
            str(config),
            "--cash",
            "1",
            "--candidate-batch-seconds",
            "0",
        ]
    )
    assert json.loads(output.read_text())["summary"]["endingCash"] == "22.5"


def test_full_book_above_five_cents_still_protects_against_crossed_exit():
    result = replay(
        header(),
        market(),
        book("1"),
        book("2", bid=970_000, ask=980_000),
        book("1", START + 2_000, bid=450_000, ask=400_000),
    )
    assert [row["side"] for row in result["fills"]] == ["BUY"]
    assert result["summary"]["endingEquity"] is None


@pytest.mark.parametrize(
    "event",
    [
        {"type": "scope", "atMs": START},
        book("1") | {"bidCovered": False},
        {"type": "delta_batch", "atMs": START, "changes": [], "touches": [1]},
        {"type": "gap", "atMs": START, "detached": True, "tokenIds": ["1"]},
    ],
)
def test_legacy_events_cannot_be_replayed_as_full_market_depth(event):
    with pytest.raises(ValueError, match="不符合历史盘口格式"):
        replay(header(), market(), event)


def test_gzip_replay_limits_read_size_before_decoding(tmp_path, monkeypatch):
    from pm_nautilus import backtest_engine

    monkeypatch.setattr(backtest_engine, "MAX_LINE_BYTES", 128)
    dataset = tmp_path / "long.ndjson.gz"
    dataset.write_bytes(gzip.compress(b"x" * 10_000))
    with backtest_engine.open_replay_input(dataset) as raw:
        with pytest.raises(ValueError, match="单行回测数据超长"):
            run_backtest(raw, preferences={}, starting_cash="1")
        assert raw.tell() == 129


def resolved_market():
    return (header(), market(), book("1"), book("2", bid=970_000, ask=980_000), settlement(1_000))


def test_public_result_never_releases_cash_by_itself():
    r = replay(*resolved_market())
    assert (
        r["coverage"]["status"] == "partial"
        and r["coverage"]["settlementCreditPolicy"] == "observed_only"
    )
    assert all(f["kind"] != "SETTLEMENT" for f in r["fills"])
    assert all(e["cash"] == "0" for e in r["equity"])
    assert r["equity"][-1]["receivable"] == "50"
    assert r["summary"]["endingCash"] == r["summary"]["realizedPnl"] == "0"
    assert r["summary"]["endingEquity"] == r["summary"]["endingReceivable"] == "50"
    assert r["summary"]["openPositionCount"] == 0 and r["summary"]["pendingSettlementCount"] == 1
    assert replay(*resolved_market(), credit(60_001), end_ms=START + 60_000) == replay(
        *resolved_market(), end_ms=START + 60_000
    )


@pytest.mark.parametrize(
    "fault", ["duplicate", "foreign", "before", "unknown", "protocol", "amount", "missing_version"]
)
def test_invalid_credit_is_rejected(fault):
    rows = list(resolved_market())
    event = credit(2_000)
    if fault == "duplicate":
        rows.append(event)
    elif fault == "foreign":
        event["tokenId"] = "999"
    elif fault == "before":
        rows.pop()
    elif fault == "unknown":
        event["conditionId"] = "other"
    elif fault == "protocol":
        event["protocolVersion"] = "v2"
    elif fault == "amount":
        event["amount"] = "9000"
    else:
        del event["protocolVersion"]
    with pytest.raises(ValueError, match="到账"):
        replay(*rows, event)


def test_snapshot_receipt_is_exactly_once_and_never_spent_from_the_other_outcome():
    rows = resolved_market()
    other = replay(*rows, credit(1_000) | {"tokenId": "2"})
    assert other["coverage"]["unmatchedCreditCount"] == 1
    assert other["summary"]["endingCash"] == "0"
    assert other["summary"]["endingReceivable"] == "50"
    at_end = replay(*rows, credit(180_000))
    assert at_end["summary"]["endingCash"] == "50"
    assert at_end["summary"]["endingReceivable"] == "0"
    zero = replay(
        *rows[:-1], settlement(1000) | {"payouts": {"1": 0, "2": 1_000_000}}, credit(1_000)
    )
    assert zero["summary"]["pendingSettlementCount"] == 0
    assert zero["summary"]["endingCash"] == "0" and zero["summary"]["realizedPnl"] == "-1"


@pytest.mark.parametrize("passes", [0, 1, 2], ids=["identified", "confirmed", "credited"])
def test_checkpoint_pending_credit_requires_observation_and_does_not_modify_source(
    tmp_path, passes
):
    ledger = tmp_path / "account.sqlite"
    clock = ReplayClock()
    clock.set_time((START - 500) * NS_PER_MS)
    runtime = create_runtime(ledger, clock=clock)
    try:
        runtime.update_preferences({}, capital="1")
        pair = tokens()
        runtime.add_tokens(pair)
        runtime.start()
        runtime.book("1", [(15_000, 100_000_000)], [(20_000, 50_000_000)])
        runtime.book("2", [(970_000, 100_000_000)], [(980_000, 50_000_000)])
        redemption = RedemptionService(runtime, None)
        redemption.identify(pair[0], {"1": 1_000_000, "2": 0})
        for _ in range(passes):
            asyncio.run(redemption.advance(runtime.business["claims"]["condition"]))
    finally:
        runtime.close()
    before = ledger.read_bytes()
    kwargs = dict(checkpoint=ledger, checkpoint_at_ms=START, workspace=tmp_path)
    rows = header(), book("1", ask=100_000)
    r = replay(*rows, **kwargs)
    assert r["summary"]["endingCash"] == ("50" if passes == 2 else "0")
    assert r["summary"]["fillCount"] == 0
    if passes < 2:
        credited = replay(*rows, credit(7_000), **kwargs)
        assert credited["summary"]["endingCash"] == "50"
        assert [row["kind"] for row in credited["fills"]] == ["SETTLEMENT"]
    else:
        with pytest.raises(ValueError, match="重复"):
            replay(*rows, credit(7_000), **kwargs)
    assert ledger.read_bytes() == before


@pytest.mark.parametrize("first_event", ["gap", "repriced", "closed"])
def test_warmup_book_cannot_trade_before_boundary_correction(first_event):
    first = {
        "gap": {"type": "gap", "atMs": START, "tokenIds": ["1"]},
        "repriced": book("1", START, ask=80_000),
        "closed": settlement(0),
    }[first_event]
    later = book("1", START + 2000, ask=80_000) if first_event != "closed" else credit(5000)
    rows = [
        header(START - 10_000),
        market(START - 10_000),
        book("1", START - 5000),
        book("2", START - 5000, bid=970_000, ask=980_000),
        first,
        later,
    ]
    if first_event == "closed":
        with pytest.raises(ValueError, match="没有可重建"):
            replay(*rows, start_ms=START)
    else:
        r = replay(*rows, start_ms=START)
        assert r["fills"] == [] and r["summary"]["endingCash"] == "1"


def test_input_evidence_uses_only_the_as_of_prefix_including_warmup():
    rows = (header(), market(), book("1"), book("2", bid=970_000, ask=980_000))
    digest = hashlib.sha256(("\n".join(map(json.dumps, rows)) + "\n").encode()).hexdigest()
    timing = dict(start_ms=START + 5, end_ms=START + 60)
    baseline = replay(*rows, **timing)
    assert baseline["coverage"]["inputPrefixSha256"] == digest
    assert replay(*rows, delta("1", 61, 450_000, 100_000_000), **timing) == baseline
    changed = replay(*rows, delta("1", 60, 450_000, 100_000_000), **timing)
    assert changed["coverage"]["inputPrefixSha256"] != digest
