"""Cheaper quote reads must still observe every rule or ledger change."""

import json
import sqlite3
from contextlib import closing

import pytest

from pm_nautilus.config import Preferences
from pm_nautilus.store import Store
from test_runtime import setup


def test_preview_reuses_serialization_only_while_all_fields_match(tmp_path, monkeypatch):
    runtime, _, token = setup(tmp_path)
    try:
        original = Preferences.model_dump_json
        calls = []

        def serialize(preferences, *args, **kwargs):
            calls.append(preferences)
            return original(preferences, *args, **kwargs)

        monkeypatch.setattr(Preferences, "model_dump_json", serialize)
        for n in range(10):
            runtime.book(token.token_id, [(15_000, 100_000_000 + n)], [(20_000, 100_000_000)])
        assert runtime.evaluations[token.event_id][0] == "READY"
        assert len(calls) == 1

        runtime.preferences.minBidAskRatioPercent = 100
        runtime.evaluate(token.event_id, dispatch=False)
        assert runtime.evaluations[token.event_id][0] == "NO_WINNER"
        assert len(calls) == 2

        # The public lists can mutate without a Pydantic assignment callback.
        runtime.preferences.selectedCategoryIds.append("other")
        assert runtime._preview_config_key() == original(runtime.preferences)
        runtime.preferences.marketTypes.remove("TERNARY")
        assert runtime._preview_config_key() == original(runtime.preferences)
        runtime.preferences.orderAmount = "1.00"
        assert runtime._preview_config_key() == original(runtime.preferences)
        runtime.preferences = Preferences()
        assert runtime._preview_config_key() == original(runtime.preferences)
        assert len(calls) == 6
        assert runtime.store.intents() == {}
    finally:
        runtime.close()


def test_status_reads_track_rollbacks_other_writers_and_noncanonical_rows(tmp_path):
    with closing(Store(tmp_path / "status.sqlite")) as store:
        store.put("status", "RUNNING")
        assert store.get("status") == "RUNNING"
        with pytest.raises(RuntimeError), store.transaction():
            store.put("status", "PAUSED")
            assert store.get("status") == "PAUSED"
            raise RuntimeError("rollback")
        assert store.get("status") == "RUNNING"
        with closing(sqlite3.connect(store.path, isolation_level=None)) as writer:
            for value in ('"PAUSED"', ' "RUNNING" ', '"OTHER"', "null"):
                writer.execute("UPDATE meta SET value=? WHERE key='status'", (value,))
                assert store.get("status") == json.loads(value)
            writer.execute("UPDATE meta SET value='broken' WHERE key='status'")
            with pytest.raises(json.JSONDecodeError):
                store.get("status")
            writer.execute("DELETE FROM meta WHERE key='status'")
            assert store.get("status", "missing") == "missing"


def test_active_intents_and_cash_reflect_uncommitted_and_rolled_back_changes(tmp_path):
    runtime, _, token = setup(tmp_path)
    try:
        intent = dict(
            token_id=token.token_id,
            event_id=token.event_id,
            side="BUY",
            terminal=False,
            cash=2_000_000,
            spent=100_000,
        )
        runtime.store.save_intent("order", intent)
        assert runtime.held_cash() == 1_900_000
        assert runtime.active_intents(token.event_id) == {"order": intent}
        with pytest.raises(RuntimeError), runtime.store.transaction():
            runtime.store.save_intent("order", intent | {"terminal": True})
            assert runtime.held_cash() == 0
            assert runtime.active_intents(token.event_id) == {}
            raise RuntimeError("rollback")
        assert runtime.held_cash() == 1_900_000
        assert runtime.active_intents(token.event_id) == {"order": intent}
    finally:
        runtime.close()
