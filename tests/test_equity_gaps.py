"""TEST gap diagnostics are observational and never substitute strict equity."""

import asyncio
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace

import pytest

from pm_nautilus.performance import HOUR_MS, PerformanceSampler
from pm_nautilus.store import Store
from pm_nautilus.test_account_view import ColdTestView
from pm_nautilus.test_accounts import ReadOnlyTestStore
from pm_nautilus.views import dashboard
from test_market_availability_views import owned_positions, unavailable
from test_runtime import setup


def test_observe_every_unpriced_reason_without_reusing_stale_bids(tmp_path):
    r, tokens = owned_positions(tmp_path, 6)
    try:
        sampler = PerformanceSampler(r)
        sampler.sample(0)
        r.disconnect(["1"])  # Retains the previous bid internally.
        r.books["2"].snapshot([(25_000, 100_000_000)], [(22_000, 1_000_000)], r.now)
        r.market_recovering.add("3")
        r.market_availability["4"] = unavailable(tokens[3])
        # Position 5 is valued, 6 has a valid empty book (zero).
        r.books["6"].snapshot([], [], r.now)
        before = deepcopy(r.business)
        sampler.sample(60_000)
        sampler.sample(120_000)
        view = sampler.view()
        point = view["points"][0]
        assert (point["sampleCount"], point["missingCount"]) == (3, 2)
        assert (point["at"], point["total"], point["pnl"]) == (0, "98.5", "-1.5")
        gap = point["gap"]
        assert (gap["from"], gap["through"], gap["count"]) == (60_000, 120_000, 2)
        assert gap["reasons"] == ["CROSSED", "NOT_READY", "RECOVERING", "UNAVAILABLE"]
        assert len(gap["marketIds"]) == 3
        assert set(gap["marketIds"]) <= {t.market_id for t in tokens[:4]}
        assert (gap["unpricedCount"], gap["unpricedCost"]) == (4, "4")
        assert (gap["estimatedTotal"], gap["estimatedPnl"]) == ("98.75", "-1.25")
        rows = r.store.db.execute(
            "SELECT pnl,total,details FROM equity_samples JOIN equity_gaps ON sample_id=id ORDER BY id"
        ).fetchall()
        assert len(rows) == 2
        for pnl, total, details in rows:
            assert pnl is total is None
            assert json.loads(details)["marketIds"] == gap["marketIds"]
        # Both projections and the cached history must survive caller mutation.
        gap["marketIds"].clear()
        gap["reasons"].clear()
        assert view["series"]["D"][0]["gap"] == sampler.view()["points"][0]["gap"]
        assert len(sampler.view()["points"][0]["gap"]["marketIds"]) == 3
        assert r.business == before
    finally:
        r.close()


def test_gap_segments_restart_recovery_clock_and_generation(tmp_path):
    r, _ = owned_positions(tmp_path)
    try:
        sampler = PerformanceSampler(r)
        r.disconnect(["1"])
        sampler.sample(HOUR_MS - 60_000)
        sampler.sample(HOUR_MS)
        sampler.sample(HOUR_MS + 60_000)
        view = sampler.view()
        first, second = view["points"]
        assert first["pnl"] is second["pnl"] is None
        assert first["gap"]["count"] == 1 and second["gap"]["count"] == 2
        assert view["series"]["D"][0]["gap"]["count"] == 3
        assert first["gap"]["estimatedPnl"] == "0"
        restarted = PerformanceSampler(r)
        # New session, skipped minute and clock reversal each split a run.
        for at in (120_000, 240_000, 180_000):
            restarted.sample(HOUR_MS + at)
            gap = restarted.view()["points"][-1]["gap"]
            assert gap["from"] == gap["through"] == HOUR_MS + at
            assert gap["count"] == 1
        point = restarted.view()["points"][-1]
        assert point["gap"]["from"] == HOUR_MS + 180_000
        assert point["gap"]["count"] == 1 and point["missingCount"] == 5
        r.book("1", [], [])
        restarted.sample(HOUR_MS + 240_000)
        point = restarted.view()["points"][-1]
        assert point["pnl"] == "-1" and point["gap"]["through"] < point["at"]
        r.disconnect(["1"])
        restarted.sample(HOUR_MS + 300_000)
        assert restarted.view()["points"][-1]["gap"]["count"] == 1
        with closing(ReadOnlyTestStore(r.store.path)) as archive:
            cold = ColdTestView(archive, 1)
            assert asyncio.run(cold.performance()) == restarted.view() == sampler.view()
            assert archive.db.total_changes == 0
        r.store.reset()
        assert restarted.view()["points"] == []
        assert r.store.db.execute("SELECT count(*) FROM equity_gaps").fetchone()[0] == 7
    finally:
        r.close()


def test_read_only_legacy_and_upgrade_leave_old_nulls_unexplained(tmp_path):
    r, _, _ = setup(tmp_path)
    try:
        db = r.store.db
        db.execute("""CREATE TABLE equity_samples(
            id INTEGER PRIMARY KEY AUTOINCREMENT, generation TEXT NOT NULL, session TEXT NOT NULL,
            at_ms INTEGER NOT NULL, pnl INTEGER, total INTEGER)""")
        db.execute(
            "INSERT INTO equity_samples VALUES(NULL,?,'legacy',0,NULL,NULL)", (r.store.generation,)
        )
        before = tuple(db.execute("SELECT * FROM equity_samples").fetchone())
        with closing(ReadOnlyTestStore(r.store.path)) as archive:
            cold = ColdTestView(archive, 1)
            history = asyncio.run(cold.performance())
            assert archive.db.total_changes == 0
        point = history["points"][0]
        assert point["missingCount"] == point["sampleCount"] == 1
        assert "gap" not in point and point["total"] is point["pnl"] is None
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='equity_gaps'").fetchone()
        assert PerformanceSampler(r).view() == history
        assert tuple(db.execute("SELECT * FROM equity_samples").fetchone()) == before
    finally:
        r.close()


@pytest.mark.parametrize("fault", ["runtime", "recovery", "claim"])
def test_no_reference_on_account_failure_even_if_there_are_missing_quotes(tmp_path, fault):
    r, _ = owned_positions(tmp_path)
    try:
        r.disconnect(["1"])
        if fault == "runtime":
            r.faulted = "private reason"
        elif fault == "recovery":
            r.business["recovery_error"] = "private reason"
        else:
            r.business["claims"]["other"] = {"state": "FAILED", "cost": 1, "amount": 1}
        sampler = PerformanceSampler(r)
        sampler.sample(0)
        point = sampler.view()["points"][0]
        gap = point["gap"]
        assert point["pnl"] is point["total"] is None
        assert gap["estimatedPnl"] is gap["estimatedTotal"] is None
        assert set(gap["reasons"]) == {"NOT_READY", "FAILED_CLAIM" if fault == "claim" else "FAULT"}
        assert "private" not in json.dumps(point)
    finally:
        r.close()


def test_no_partial_gap_on_analytics_write_failure(tmp_path):
    r, _ = owned_positions(tmp_path)
    try:
        sampler = PerformanceSampler(r)
        sampler.sample(0)
        r.disconnect(["1"])
        db = r.store.db
        db.execute("""CREATE TRIGGER reject BEFORE INSERT ON equity_gaps
            BEGIN SELECT RAISE(ABORT,'test write error'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            sampler.sample(60_000)
        assert db.execute("SELECT count(*) FROM equity_samples").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM equity_gaps").fetchone()[0] == 0
        assert not db.in_transaction
    finally:
        r.close()


def test_malformed_optional_details_dont_break_history_or_create_estimates(tmp_path):
    r, _ = owned_positions(tmp_path)
    try:
        sampler = PerformanceSampler(r)
        sampler.sample(0)
        r.disconnect(["1"])
        sampler.sample(60_000)
        r.store.db.execute("UPDATE equity_gaps SET details='bad json'")
        legacy = PerformanceSampler(r, read_only=True).view()["points"][0]
        assert legacy["missingCount"] == 1 and "gap" not in legacy
        assert legacy["pnl"] == "-0.25"
        sampler.sample(120_000)
        sampler.sample(180_000)
        point = sampler.view()["points"][0]
        assert point["missingCount"] == 3 and point["gap"]["count"] == 2
        # A valid sample at an identical clock reading supersedes any reference.
        r.book("1", [], [])
        sampler.sample(180_000)
        point = sampler.view()["points"][0]
        assert "gap" not in point and point["pnl"] == "-1"
    finally:
        r.close()


def test_live_never_creates_gap_table_or_returns_test_estimates(tmp_path):
    store = Store(tmp_path / "live.sqlite", "LIVE")
    try:
        runtime = SimpleNamespace(
            store=store,
            mode="LIVE",
            business=Store.empty_business(),
            faulted=None,
            client=SimpleNamespace(ready=False),
            cash=lambda: 0,
            held_cash=lambda: 0,
        )
        sampler = PerformanceSampler(runtime)
        sampler.sample(0)
        point = sampler.view()["points"][0]
        assert point["pnl"] is point["total"] is None
        assert "gap" not in point and "missingCount" not in point
        assert not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='equity_gaps'"
        ).fetchone()
    finally:
        store.close()


def test_market_summary_includes_optional_gamma_observations(tmp_path):
    r, _, _ = setup(tmp_path)
    try:
        service = SimpleNamespace(scan_status={}, categories=[], stream_diagnostics=lambda: {})
        assert "gammaHttp" not in dashboard(r, service, limit=0)["marketScan"]["diagnostics"]
        service.gamma = SimpleNamespace(diagnostics=lambda: {"requests": 42})
        diagnostics = dashboard(r, service, limit=0, compact_diagnostics=True)["marketScan"][
            "diagnostics"
        ]
        assert diagnostics["gammaHttp"] == {"requests": 42}
    finally:
        r.close()
