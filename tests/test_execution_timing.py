"""Verify TEST order chronology, including pre-fix ledgers and restarts."""

import json
import sqlite3

from pm_nautilus.backtest_compare import export_observed
from pm_nautilus.execution import TestExecution as SimulatedExecution
from pm_nautilus.strategy import Runtime

from test_runtime import DAY, setup


def test_order_events_use_their_own_clock_and_persist_provenance(tmp_path, monkeypatch):
    runtime, clock, _ = setup(tmp_path)
    original = SimulatedExecution._send_order_event

    def delayed(self, event):
        original(self, event)
        clock.set_time(clock.timestamp_ns() + 1_250_000)

    monkeypatch.setattr(SimulatedExecution, "_send_order_event", delayed)
    path = tmp_path / "test.sqlite"
    try:
        runtime.book("1", [(15_000, 100_000_000)], [(20_000, 25_000_000), (21_000, 30_000_000)])
        clock.set_time(DAY + 2_000_000)
        runtime.start()
        runtime.book("1", [(450_000, 20_000_000)], [(460_000, 100_000_000)])
        events = [e for _, e in runtime.store.events()]
        times = [e.ts_event for e in events]
        assert times == sorted(times)
        names = [type(e).__name__ for e in events]
        fills = [e for e in events if type(e).__name__ == "OrderFilled"]
        assert len(fills) >= 3
        assert fills[0].info["pm_book_observed_ns"] == DAY
        assert fills[0].info["pm_book_ns"] == DAY
        assert fills[0].info["pm_decision_ns"] <= fills[0].info["pm_submitted_ns"]
        assert fills[0].info["pm_submitted_ns"] == times[names.index("OrderSubmitted")]
        assert times[names.index("OrderUpdated")] < fills[0].ts_event < fills[1].ts_event
        assert runtime.validate()["ok"]
        cash = runtime.cash()
    finally:
        runtime.close()
    restored = Runtime(path, clock=clock)
    try:
        assert restored.cash() == cash
        assert [e.ts_event for _, e in restored.store.events()] == times
        assert restored.validate()["ok"]
    finally:
        restored.close()


def test_observed_window_uses_creation_time_of_legacy_delayed_fill(tmp_path):
    runtime, _, _ = setup(tmp_path)
    try:
        runtime.book("1", [(15_000, 100_000_000)], [(20_000, 50_000_000)])
        runtime.start()
    finally:
        runtime.close()
    path = tmp_path / "test.sqlite"
    db = sqlite3.connect(path)
    try:
        event = json.loads(
            db.execute("SELECT payload FROM native_events WHERE kind='OrderFilled'").fetchone()[0]
        )
        event["ts_init"] = DAY + 1_000_001
        event["info"].pop("pm_submitted_ns")
        db.execute(
            "UPDATE native_events SET payload=? WHERE kind='OrderFilled'",
            (json.dumps(event).encode(),),
        )
        db.commit()
    finally:
        db.close()
    start = DAY // 1_000_000
    original = path.read_bytes()
    assert not export_observed(path, start, start + 1)["fills"]
    (fill,) = export_observed(path, start + 2, start + 3)["fills"]
    assert fill["atMs"] == start + 2
    assert fill["eventNs"] == str(DAY)
    assert fill["initNs"] == str(DAY + 1_000_001)
    assert fill["submittedNs"] is None
    assert path.read_bytes() == original
