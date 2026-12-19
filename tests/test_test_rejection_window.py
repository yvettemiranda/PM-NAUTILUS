"""Compare TEST control ticks with a full scan across boundaries and mutations."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from pm_nautilus import strategy
from pm_nautilus.test_runtime import TestRuntime, TestTokenRegistry
from test_refresh_allocation import DAY, make_runtime, observation


@pytest.fixture
def large(tmp_path):
    runtime, clock = make_runtime(tmp_path / "large.sqlite", TestRuntime)
    try:
        base = runtime.tokens["1"]
        for i in range(4096):
            tid = str(1000 + i)
            runtime.tokens[tid] = replace(base, token_id=tid, ends_ns=100 * DAY)
        yield runtime, clock
    finally:
        runtime.close()


def compare(runtime):
    def state():
        runtime.refresh_eligibility()
        return (
            observation(runtime),
            list(runtime.eligibility_rejections.items()),
            runtime.eligible_by_protocol,
        )

    # A caller-supplied candidate list takes the uncached path.
    before = runtime._static_rejections
    actual = state()
    saved = runtime._static_rejections
    runtime._eligibility_candidates = lambda: list(TestRuntime._eligibility_candidates(runtime))
    try:
        assert actual == state()
    finally:
        del runtime._eligibility_candidates
        runtime._static_rejections = saved
    return before is saved


def test_recheck_active_candidates_and_skip_only_repeated_static_failures(large, monkeypatch):
    runtime, clock = large
    check = Mock(wraps=strategy.static_reason)
    monkeypatch.setattr(strategy, "static_reason", check)
    runtime.refresh_eligibility()
    assert check.call_count == len(runtime.tokens)
    check.reset_mock()
    clock.set_time(DAY + 1)
    runtime.refresh_eligibility()
    assert check.call_count == 65
    assert runtime.eligibility_rejections == {"DURATION_ABOVE_MAX": 4096}
    runtime.market_availability["1"] = {
        "status": "UNAVAILABLE",
        "marketId": "market-0",
        "conditionId": "condition-0",
    }
    assert compare(runtime)
    assert "1" not in runtime.monitored
    runtime.market_availability.clear()
    runtime.business["settled"].append(runtime.tokens["1"].condition_id)
    assert compare(runtime)
    assert "1" not in runtime.monitored


def test_time_boundaries_expiry_and_clock_rollback(large):
    runtime, clock = large
    period = 300_000_000_000
    base = runtime.tokens["1"]
    for offset in [10, period, period + 1]:
        for data in [
            dict(opened_ns=DAY + offset),
            dict(ends_ns=DAY + offset),
            dict(game_start_ns=DAY + offset, ends_ns=100 * DAY),
            dict(game_start_ns=DAY + offset, ends_ns=DAY),
            dict(ends_ns=DAY * 5 + 5 * offset),
        ]:
            for _ in range(2):
                tid = str(20000 + len(runtime.tokens))
                runtime.tokens[tid] = replace(base, token_id=tid, **data)
    assert not compare(runtime)
    for shift in [1, 9, 10, 11, period - 1]:
        clock.set_time(DAY + shift)
        assert compare(runtime)
    clock.set_time(DAY + period)
    assert not compare(runtime)
    clock.set_time(DAY + period + 1)
    assert compare(runtime)
    clock.set_time(DAY)
    assert not compare(runtime)


def test_invalidation_on_preference_tag_registry_and_pause_changes(large):
    r, _ = large
    assert not compare(r)
    assert compare(r)
    r.preferences.marketTypes.append("MULTI")
    assert not compare(r)
    r.tokens["1002"] = replace(r.tokens["1002"], ends_ns=10 * DAY)
    assert not compare(r)
    assert "1002" in r.monitored
    r.preferences.selectedCategoryIds.append("official")
    r.preferences.allCategories = False
    assert not compare(r)
    r.official_tags.clear()
    assert not compare(r)
    assert not r.monitored
    r.tokens = TestTokenRegistry(r.tokens)
    assert not compare(r)
    r.store.put("status", "PAUSED")
    assert not compare(r)
    assert r._static_rejections is None
    r.store.put("status", "RUNNING")
    assert not compare(r)
    r.tokens.pop("1001")
    assert not compare(r)
    assert compare(r)
