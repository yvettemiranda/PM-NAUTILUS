"""Read-only TEST diagnostics and strict accounting separation."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

from pm_nautilus.app import capture_summary
from pm_nautilus.depth_observer import DepthObserver, depth_result
from pm_nautilus.rules import Fill
from pm_nautilus.views import dashboard
from test_runtime import setup


def test_capacity_summary_never_exports_paths_or_raw_errors():
    value = dict(status="recording", archiveWarning=True, archiveBytes=42)
    recorder = SimpleNamespace(status=lambda: value | dict(error="private", days=["secret-path"]))
    assert capture_summary(recorder) == value
    assert capture_summary(None) == {"status": "error"}


def test_quote_tiers_are_cumulative_and_symmetric():
    levels = [(10, 1), (20, 4)]
    assert depth_result({9: 1, 19: 4}, levels, True) == "covered"
    assert depth_result({11: 5}, levels, True) == "insufficient"
    assert depth_result({10: 1, 19: 3}, levels, True) == "insufficient"
    assert depth_result({21: 4, 10: 1}, levels, False) == "covered"
    assert depth_result({19: 5}, levels, False) == "insufficient"


def test_observation_does_not_touch_orders_cash_or_consumed_depth(tmp_path):
    async def run():
        runtime, _, token = setup(tmp_path)
        try:
            observer = runtime.depth_observer = DepthObserver(runtime.store.generation)
            runtime.quote_counts = {}
            runtime.add_tokens([replace(token, token_id="8", open=False)])
            runtime.book("1", [(15_000, 100_000_000)], [(20_000, 50_000_000)])
            runtime.start()
            runtime.pause()
            before = runtime.store.db.total_changes
            assert observer.counts["v1"]["buy"] == 1
            assert runtime.books["1"].ask.available() == []
            await asyncio.sleep(0.32)
            scan = dashboard(runtime, limit=0, position_limit=0)["marketScan"]["diagnostics"]
            assert scan["rejectionCounts"]["CLOSED"] == 1
            assert scan["quoteCounts"]["QUOTE_PASS"] >= 1
            assert scan["byProtocol"]["v1"] == dict(
                positions=1, cost="1", unpriced=0, knownUnrealizedPnl="-0.25", eligibleTokens=1
            )
            assert scan["byProtocol"]["v2"]["positions"] == 0
            assert scan["depthObservation"]["byProtocol"]["v1"]["covered"] == 1
            assert runtime.store.db.total_changes == before
            assert runtime.cash() == 99_000_000
            assert runtime.books["1"].ask.available() == []
            assert len(runtime.store.intents()) == 1
            assert runtime.validate()["ok"]
        finally:
            runtime.close()

    asyncio.run(run())


def test_disconnected_or_overloaded_samples_are_unknown_and_generation_isolated(tmp_path):
    async def run():
        runtime, _, token = setup(tmp_path)
        try:
            observer = DepthObserver("a")
            observer.max_pending = 1
            observer.delay = 0.01
            runtime.book("1", [(15_000, 100_000_000)], [(20_000, 50_000_000)])
            next_token = replace(token, protocol_version="v2")
            fills = [Fill(15_000, 1, 1, 0, 0)]
            observer.observe(runtime, next_token, False, fills, "a")
            observer.observe(runtime, next_token, False, fills, "a")
            runtime.books["1"].disconnect()
            await asyncio.sleep(0.03)
            assert observer.snapshot("a")["byProtocol"]["v2"]["unknown"] == 2
            assert observer.snapshot("b")["byProtocol"]["v2"] == {}
            observer.observe(runtime, next_token, False, [], "b")
            assert observer.snapshot("b")["byProtocol"]["v2"] == {"orders": 1, "noFill": 1}
        finally:
            runtime.close()

    asyncio.run(run())
