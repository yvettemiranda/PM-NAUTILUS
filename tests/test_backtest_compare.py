"""Check the actual SQLite export and comparison data path."""

from copy import deepcopy

import pytest
from nautilus_trader.common.component import TestClock as ReplayClock

from pm_nautilus.backtest_compare import compare, export_observed, COMPARISON_SCHEMA
from pm_nautilus.performance import PerformanceSampler
from pm_nautilus.test_runtime import create_runtime

from test_backtest_engine import END, NS_PER_MS, START, book, header, market, replay, tokens


def test_database_export_compares_unaggregated_fills_and_respects_time_window(tmp_path):
    path = tmp_path / "backup.sqlite"
    clock = ReplayClock()
    clock.set_time(START * NS_PER_MS)
    runtime = create_runtime(path, clock=clock)
    try:
        runtime.update_preferences({}, capital="1")
        runtime.start()
        runtime.add_tokens(tokens())
        runtime.book("1", [(15_000, 100_000_000)], [(20_000, 25_000_000), (21_000, 30_000_000)])
        runtime.book("2", [(970_000, 100_000_000)], [(980_000, 50_000_000)])
        PerformanceSampler(runtime).sample(START)
        clock.set_time((END + 1) * NS_PER_MS)
        runtime.book("1", [(450_000, 100_000_000)], [(460_000, 100_000_000)])
    finally:
        runtime.close()
    original = path.read_bytes()
    observed = export_observed(path, START, END)
    assert observed["schema"] == COMPARISON_SCHEMA
    assert [row["price"] for row in observed["fills"]] == ["0.020000", "0.021000"]
    assert path.read_bytes() == original
    result = replay(
        header(),
        market(),
        book("1") | {"asks": [[20_000, 25_000_000], [21_000, 30_000_000]]},
        book("2", bid=970_000, ask=980_000),
    )
    comparison = compare(result, observed)
    assert comparison["fullFillLists"]
    assert comparison["pairedMatches"] == comparison["exactMatches"] == 2
    assert comparison["unmatchedObserved"] == comparison["unmatchedReplayed"] == 0
    assert comparison["equityComparison"]["pairedValuedSamples"] == 1
    assert comparison["equityComparison"]["meanAbsoluteTotalDelta"] == "0"
    assert comparison["equityComparison"]["replaySamplesWithoutNearbyObservation"] > 0


def test_pairings_are_one_to_one_and_report_each_mismatch_and_truncation():
    row = {
        "atMs": START + 100,
        "tokenId": "1",
        "side": "BUY",
        "kind": "BUY",
        "price": "0.02",
        "quantity": "10",
        "fee": "0",
        "amount": "0.2",
    }
    observed = {
        "schema": COMPARISON_SCHEMA,
        "startMs": START,
        "endMs": END,
        "fills": [row, row | {"atMs": START + 1_000}, row | {"tokenId": "2"}],
        "summary": {"fillCount": 3, "fillsTruncated": False},
    }
    result = {
        "status": "completed",
        "startMs": START,
        "endMs": END,
        "fills": [row, row | {"price": "0.021", "atMs": START + 1_002}, row | {"tokenId": "3"}],
        "summary": {"fillCount": 4, "fillsTruncated": True},
    }
    report = compare({"result": result}, observed, tolerance_ms=10)
    assert report["exactMatches"] == report["pairedWithinPriceAndQuantityTolerance"] == 1
    assert report["pairedMatches"] == 2
    assert report["unmatchedObserved"] == report["unmatchedReplayed"] == 1
    assert report["matchedDetails"][0]["atDeltaMs"] == 2
    assert report["matchedDetails"][0]["priceDelta"] == "0.001"
    assert not report["fullFillLists"] and report["replayOmittedCount"] == 1
    adjusted = compare(result, observed, tolerance_ms=10, tolerance_price="0.001")
    assert adjusted["pairedWithinPriceAndQuantityTolerance"] == 2
    bad = deepcopy(observed)
    del bad["schema"]
    with pytest.raises(ValueError, match="逐笔成交"):
        compare(result, bad)


def test_equity_comparison_never_values_gaps_or_interpolates():
    actual = {
        "schema": COMPARISON_SCHEMA,
        "startMs": START,
        "endMs": END,
        "fills": [],
        "summary": {"fillCount": 0, "fillsTruncated": False},
        "equity": [
            {"atMs": START + 3_000, "total": "4", "pnl": "3"},
            {"atMs": START + 62_000, "total": None, "pnl": None},
        ],
    }
    replay = {
        "status": "completed",
        "startMs": START,
        "endMs": END,
        "fills": [],
        "summary": {"fillCount": 0, "fillsTruncated": False},
        "equity": [
            {"atMs": START + 6_000, "total": "5", "pnl": "4"},
            {"atMs": START + 64_000, "total": "6", "pnl": "5"},
            {"atMs": START + 120_000, "total": "7", "pnl": "6"},
        ],
    }
    matched = compare(replay, actual)["equityComparison"]
    assert matched["pairedValuedSamples"] == 1
    assert matched["pairedUnpricedSamples"] == 1
    assert matched["replaySamplesWithoutNearbyObservation"] == 1
    assert matched["meanAbsoluteTotalDelta"] == "1"
    assert matched["maxObservedMatchSkewMs"] == 3_000


def test_only_matching_confirmed_receipts_are_exported_for_replay(tmp_path):
    import asyncio
    import json
    import sqlite3

    from test_backtest_credit_timing import END as window_end, credit, reference, simulate, offer

    path = tmp_path / "end.sqlite"
    asyncio.run(reference(path, False))
    before = path.read_bytes()
    observed = export_observed(path, START, window_end)
    assert observed["settlementCredits"] == [credit(5_000)]
    assert observed["unverifiedSettlementCount"] == 0
    assert export_observed(path, START, START + 4_999)["settlementCredits"] == []
    result = simulate(*observed["settlementCredits"], offer("5", 6_000))
    report = compare(result, observed, tolerance_ms=0)
    assert report["exactMatches"] == len(observed["fills"]) == 4
    assert report["fullFillLists"]
    assert path.read_bytes() == before
    db = sqlite3.connect(path)
    try:
        row = db.execute("SELECT payload FROM business_parts WHERE collection='claims'").fetchone()
        old = json.loads(row[0])
        old.pop("credited_event")
        db.execute(
            "UPDATE business_parts SET payload=? WHERE collection='claims'", (json.dumps(old),)
        )
        db.commit()
    finally:
        db.close()
    summary = export_observed(path, START, window_end)
    assert summary["settlementCredits"] == [] and summary["unverifiedSettlementCount"] == 1
    assert summary["fills"] == observed["fills"]


def test_equity_matching_is_causal_with_exact_zero_tolerance():
    window = dict(
        startMs=START, endMs=END, fills=[], summary={"fillCount": 0, "fillsTruncated": False}
    )
    observed = dict(
        window,
        schema=COMPARISON_SCHEMA,
        equity=[
            {"atMs": START + 10, "total": "2", "pnl": None},
            {"atMs": START + 11, "total": "3", "pnl": None},
            {"atMs": START + 15, "total": "4", "pnl": "2"},
        ],
    )
    result = dict(
        window,
        status="completed",
        equity=[
            {"atMs": START + 9, "total": "5", "pnl": "1"},
            {"atMs": START + 10, "total": "3", "pnl": "1"},
            {"atMs": START + 14, "total": "7", "pnl": "1"},
        ],
    )
    exact = compare(result, observed, tolerance_ms=0)["equityComparison"]
    assert exact["pairedValuedSamples"] == 1
    assert exact["replaySamplesWithoutNearbyObservation"] == 2
    assert exact["pairedPnlSamples"] == 0
    assert exact["meanAbsolutePnlDelta"] is None
    near = compare(result, observed, tolerance_ms=10)["equityComparison"]
    assert near["replaySamplesWithoutNearbyObservation"] == 1
    assert near["pairedValuedSamples"] == near["valuedPairsWithoutPnl"] == 2
    assert near["maxObservedMatchSkewMs"] == 3


def test_exact_pairs_do_not_hide_reordering_or_accounting_differences():
    buy = dict(
        atMs=START,
        tokenId="1",
        side="BUY",
        kind="BUY",
        price="0.02",
        quantity="10",
        fee="0",
        amount="0.2",
    )
    paid = buy | dict(side="SELL", kind="SETTLEMENT", price="1", amount="10")
    window = dict(
        startMs=START,
        endMs=END,
        fills=[buy, paid],
        summary={"fillCount": 2, "fillsTruncated": False},
    )
    actual = window | dict(schema=COMPARISON_SCHEMA)
    run = window | dict(status="completed", fills=[paid, buy])
    report = compare(run, actual)
    assert report["exactMatches"] == 2
    assert not report["fillFlowComparison"]["sameOrderedFills"]
    run["fills"] = [
        buy | {"quantity": "9", "amount": "0.19", "fee": "0.01"},
        paid | {"amount": "8"},
    ]
    flows = compare(run, actual)["fillFlowComparison"]
    assert flows["tokenQuantityDeltaExamples"] == {"1": "-1"}
    assert flows["feeDelta"] == "0.01"
    assert flows["settlementCreditDelta"] == "-2"
    assert flows["netCashFlowDelta"] == "-1.99"
    run["summary"] = {"fillCount": 3, "fillsTruncated": True}
    assert compare(run, actual)["fillFlowComparison"] is None
