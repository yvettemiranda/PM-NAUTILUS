"""Offline TEST contract. Run in separate interpreters against two src directories.

The fixed input and normalization are shared, but no strategy code or database
is shared. Only deterministic, generated test data goes to stdout.
"""

import asyncio
import json
import tempfile
from dataclasses import replace
from pathlib import Path

from nautilus_trader.common.component import TestClock

from pm_nautilus.market import MarketService
from pm_nautilus.redemption import RedemptionService
from pm_nautilus.test_market import TestMarketHub
from pm_nautilus.test_runtime import TestRuntime
from test_test_optimization_equivalence import (
    DAY,
    book_message,
    replay_workload,
    semantic_state,
    token_set,
)


async def lifecycle(path, fees, payout, version):
    clock = TestClock()
    clock.set_time(DAY)
    tokens = [replace(t, protocol_version=version) for t in token_set(8, siblings=True, fees=fees)]
    runtime = TestRuntime(path, clock=clock)
    service = MarketService(runtime)
    results = []

    def save():
        assert runtime.validate()["ok"]
        results.append(semantic_state(runtime))

    def quote(t, delta, **levels):
        clock.set_time(DAY + delta)
        service.message(book_message(t, DAY + delta, **levels), {t.token_id})

    try:
        # Cash covers only three of four markets. This also exercises ordering.
        runtime.update_preferences(
            {"orderAmount": "2" if fees else "1"}, capital="6" if fees else "3"
        )
        runtime.add_tokens(tokens)
        for token in tokens:
            quote(token, 0)
        quote(tokens[0], 1_000_000, bid=40_000, ask=60_000)
        runtime.start()
        runtime.pause()
        save()
        cycles = runtime.business["cycles"]
        assert len(cycles) == 3 and cycles["event-0"]["token_id"] == "2"
        held = [tokens[int(c["token_id"]) - 1] for c in cycles.values()]
        quote(held[0], 1_000_000_000, bid=90_000, ask=100_000)
        save()
        quote(held[1], 2_000_000_000, bid=15_000)
        save()
        quote(held[1], 33_000_000_000, bid=14_000)
        save()
        assert held[1].event_id in runtime.business["banned"]
        t = held[2]
        peer = next(v for v in tokens if v != t and v.condition_id == t.condition_id)
        redemption = RedemptionService(runtime, None)
        redemption.identify(t, {t.token_id: payout, peer.token_id: 1_000_000 - payout})
        await redemption.advance(runtime.business["claims"][t.condition_id])
        save()
        await service.close()
        runtime.close()
        runtime = TestRuntime(path, clock=clock)
        service = MarketService(runtime)
        save()
        claim = runtime.business["claims"][t.condition_id]
        redemption = RedemptionService(runtime, None)
        await redemption.advance(claim)
        await redemption.advance(claim)
        assert claim["state"] == "CREDITED" and not runtime.business["cycles"]
        save()
        return results
    finally:
        await service.close()
        runtime.close()


async def compare(root):
    cases = {}
    for version in ("v1", "v2"):
        for fees in (False, True):
            for payout in (0, 500_000, 1_000_000):
                name = f"{version}-{fees}-{payout}"
                cases[name] = await lifecycle(root / name / "test.sqlite", fees, payout, version)
    # The earlier full-feed option is used only by the legacy test workload.
    previous = TestRuntime.paused_full_feed
    try:
        TestRuntime.paused_full_feed = True
        for n in (1, 10):
            states, _ = await replay_workload(TestRuntime, TestMarketHub, root / f"scale-{n}", n)
            cases[f"scale-{n}"] = states
    finally:
        TestRuntime.paused_full_feed = previous
    return cases


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        print(
            json.dumps(asyncio.run(compare(Path(scratch))), sort_keys=True, separators=(",", ":"))
        )
