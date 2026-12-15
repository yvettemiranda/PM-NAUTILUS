"""Offline metadata failures must not leak into ownership or journal replay."""

import asyncio
import sqlite3
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest

from pm_nautilus.redemption import RedemptionService
from pm_nautilus.store import Store
from pm_nautilus.strategy import Runtime
from pm_nautilus.test_market import TestMarketHub as MarketHub
from pm_nautilus.test_market import create_market_service
from pm_nautilus.test_runtime import create_runtime
from test_market_availability import absent_book, idle_socket
from test_market_efficiency import public_book
from test_runtime import setup


def fixture_data(path):
    reference, clock, token = setup(path / "reference")
    reference.close()
    return clock, token


def isolated_hub():
    hub = MarketHub(httpx.MockTransport(lambda _: absent_book()))
    hub.socket = idle_socket
    return hub


@pytest.mark.parametrize("fail_once", [False, True], ids=["control", "write-failure"])
def test_metadata_survives_order_and_restart(tmp_path, fail_once):
    """第二条写入中断后，原样重试，再次启动及成交，核对重新打开的账本。"""
    clock, first = fixture_data(tmp_path)
    second = replace(first, token_id="2", direction="NO")
    path = tmp_path / "scratch" / "state.sqlite"

    async def run():
        account = create_runtime(path, clock=clock, mode="TEST")
        hub = isolated_hub()
        service = create_market_service(account, hub=hub)
        try:
            await service.start_async()
            hub.runtime.add_tokens([first, second])
            hub.discovery_version = 1
            if fail_once:
                # The trigger belongs to this temporary connection alone.
                account.store.db.execute(
                    """CREATE TEMP TRIGGER failed_row BEFORE INSERT ON tokens
                       WHEN NEW.token_id='2' BEGIN
                       SELECT RAISE(ABORT,'simulated failure'); END"""
                )
                try:
                    hub.apply_discovery(service)
                    assert account.status == "PAUSED"
                    assert service.scan_status.get("serviceError")
                    assert not account.store.db.execute("SELECT 1 FROM tokens").fetchone()
                    assert not account.store.intents()
                    assert not account.tokens and not account.condition_token_ids(
                        first.condition_id
                    )
                    assert hub.consumer_versions.get(service) != hub.discovery_version
                finally:
                    account.store.db.execute("DROP TRIGGER failed_row")
            hub.apply_discovery(service)
            if account.status == "PAUSED":
                await service.start_async()
            await hub.sync_subscriptions()
            hub.message(public_book(first, quantity="50"), {"1", "2"})
            hub.message(public_book(second, bid="0.98", ask="0.99", quantity="50"), {"1", "2"})
            ids = {row[0] for row in account.store.db.execute("SELECT token_id FROM tokens")}
            assert ids == set(account.tokens) == {"1", "2"}
            assert account.validate()["ok"]
            assert len(account.store.intents()) == len(account.business["cycles"]) == 1
            cash = account.cash()
        finally:
            await service.close()
            await hub.close()
            account.close()

        reopened = create_runtime(path, clock=clock, mode="TEST")
        try:
            assert ids == set(reopened.tokens) == {"1", "2"}
            assert reopened.validate()["ok"]
            assert reopened.cash() == cash
            assert len(reopened.store.intents()) == len(reopened.business["cycles"]) == 1
        finally:
            reopened.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["tags", "commit"])
def test_metadata_batch_does_not_publish_before_commit(tmp_path, monkeypatch, failure):
    clock, token = fixture_data(tmp_path)
    path = tmp_path / "account.sqlite"
    runtime = create_runtime(path, clock=clock, mode="TEST")
    updated = replace(token, tick=10_000)
    another = replace(token, token_id="2", direction="NO")
    db = runtime.store.db
    try:
        runtime.add_tokens([token], ["original"])
        runtime.native.ensure_instrument(token)
        before = runtime.test_market_epoch, runtime.tokens.test_version, set(runtime.dirty)
        if failure == "tags":
            db.executescript("""
                CREATE TEMP TRIGGER fail_tags BEFORE INSERT ON meta
                WHEN NEW.key='official_tags' BEGIN
                    SELECT RAISE(ROLLBACK, 'controlled tag failure');
                END;
            """)
        else:
            db.executescript("""
                CREATE TABLE parent(id INTEGER PRIMARY KEY);
                CREATE TABLE child(id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED);
                CREATE TEMP TRIGGER fail_tags AFTER UPDATE ON meta
                WHEN NEW.key='official_tags' BEGIN INSERT INTO child VALUES(1); END;
            """)
        with monkeypatch.context() as patch:
            publish = Mock(side_effect=AssertionError("attempted native publication"))
            patch.setattr("pm_nautilus.strategy.make_instrument", publish)
            with pytest.raises(sqlite3.IntegrityError):
                runtime.add_tokens([updated, another], ["new"])
            publish.assert_not_called()
        assert not db.in_transaction
        assert runtime.tokens == runtime.store.tokens() == {"1": token}
        assert runtime.official_tags == {"original"}
        assert runtime.store.get("official_tags") == ["original"]
        assert runtime.condition_token_ids(token.condition_id) == ("1",)
        assert before == (runtime.test_market_epoch, runtime.tokens.test_version, runtime.dirty)
        assert not runtime.faulted
        db.execute("DROP TRIGGER fail_tags")
        runtime.add_tokens([updated, another], ["new"])
    finally:
        runtime.close()
    reopened = create_runtime(path, clock=clock, mode="TEST")
    try:
        assert reopened.tokens == {"1": updated, "2": another}
        assert reopened.official_tags == {"new"}
    finally:
        reopened.close()


def test_native_publication_failure_blocks_start_until_reopen(tmp_path, monkeypatch):
    runtime, clock, token = setup(tmp_path)
    updated = replace(token, tick=10_000)
    another = replace(token, token_id="2", direction="NO")
    try:
        runtime.native.ensure_instrument(token)
        runtime.start()

        def fail(_):
            assert not runtime.store.db.in_transaction
            assert runtime.tokens == runtime.store.tokens() == {"1": updated, "2": another}
            assert runtime.store.get("official_tags") == ["new"]
            raise RuntimeError("controlled native failure")

        with monkeypatch.context() as patch:
            patch.setattr("pm_nautilus.strategy.make_instrument", fail)
            with pytest.raises(RuntimeError, match="controlled native failure"):
                runtime.add_tokens([updated, another], ["new"])
        assert runtime.status == "PAUSED" and runtime.faulted
        runtime.add_tokens([updated, another], ["new"])
        assert not runtime.validate()["ok"]
        with pytest.raises(ValueError, match="合约元数据"):
            runtime.start()
        assert not runtime.store.intents()
    finally:
        runtime.close()
    reopened = Runtime(tmp_path / "test.sqlite", clock=clock)
    try:
        assert reopened.tokens == {"1": updated, "2": another}
        assert reopened.official_tags == {"new"}
        assert not reopened.faulted and reopened.validate()["ok"]
    finally:
        reopened.close()


def test_repeated_metadata_only_writes_and_publishes_the_final_change(tmp_path, monkeypatch):
    from pm_nautilus.strategy import make_instrument

    runtime, _, token = setup(tmp_path)
    try:
        runtime.native.ensure_instrument(token)
        updated = replace(token, tick=10_000)
        saved = Mock(wraps=runtime.store.save_token)
        published = Mock(wraps=make_instrument)
        monkeypatch.setattr(runtime.store, "save_token", saved)
        monkeypatch.setattr("pm_nautilus.strategy.make_instrument", published)
        runtime.add_tokens(iter([token, updated, updated]), ["b", "a", "a"])
        changes = runtime.store.db.total_changes
        runtime.add_tokens([updated, token, updated], ["a", "b"])
        runtime.add_tokens([updated] * 1000)
        assert runtime.store.db.total_changes == changes
        assert runtime.store.get("official_tags") == ["a", "b"]
        saved.assert_called_once_with(updated)
        published.assert_called_once_with(updated)
    finally:
        runtime.close()


def test_duplicate_or_cold_token_cannot_rebind_an_existing_v2_identity(tmp_path):
    runtime, _, token = setup(tmp_path)
    cold = replace(token, token_id="2", protocol_version="v2", open=False)
    rebound = replace(cold, direction="NO", open=True)
    try:
        with pytest.raises(ValueError, match="身份"):
            runtime.add_tokens([cold, rebound])
        assert runtime.store.tokens() == {"1": token}
        runtime.add_tokens([cold])
        runtime.release_unmonitored()
        assert "2" not in runtime.tokens
        with pytest.raises(ValueError, match="身份"):
            runtime.add_tokens([rebound])
        assert runtime.store.tokens()["2"] == cold
        assert "2" not in runtime.tokens
    finally:
        runtime.close()


@pytest.mark.parametrize("source", ["order", "cycle", "target", "claim", "unburned_rights"])
def test_missing_recovery_metadata_refuses_start_and_reopen(tmp_path, source):
    runtime, clock, token = setup(tmp_path)
    try:
        if source == "order":
            runtime.store.save_intent(
                "old", dict(event_id="old", token_id="2", side="SELL", terminal=True)
            )
        elif source == "cycle":
            runtime.business["cycles"]["old"] = {"token_id": "2"}
        elif source == "target":
            runtime.business["targets"]["old"] = {"event_id": "event", "token_id": "2"}
        else:
            claim = dict(state="CREDITED", token_id="2")
            if source == "unburned_rights":
                claim.update(token_id="1", unburned_rights={"2": 5})
            runtime.business["claims"][token.condition_id] = claim
        runtime.store.put("business", runtime.business)
        result = runtime.validate()
        assert not result["ok"] and "合约元数据" in result["errors"][0]
        assert asyncio.run(runtime.validate_async()) == result
        with pytest.raises(ValueError, match="合约元数据"):
            runtime.start()
        assert runtime.status == "PAUSED"
    finally:
        runtime.close()
    with pytest.raises(ValueError, match="合约元数据"):
        Runtime(tmp_path / "test.sqlite", clock=clock)


def test_in_memory_ownership_cannot_hide_missing_or_divergent_persisted_metadata(tmp_path):
    runtime, clock, token = setup(tmp_path)
    try:
        runtime.book("1", [(15_000, 100_000_000)], [(20_000, 50_000_000)])
        runtime.start()
        runtime.pause()
        RedemptionService(runtime, None).identify(token, {"1": 0, "unowned": 1_000_000})
        runtime.add_tokens([replace(token, open=False)])
        assert runtime.validate()["ok"]
        runtime.store.save_token(replace(token, condition_id="wrong"))
        assert not runtime.validate()["ok"]
        runtime.store.db.execute("DELETE FROM tokens WHERE token_id='1'")
        assert runtime.tokens["1"].condition_id == token.condition_id
        assert not runtime.validate()["ok"]
    finally:
        runtime.close()
    with pytest.raises(ValueError, match="合约元数据"):
        Runtime(tmp_path / "test.sqlite", clock=clock)


def test_restore_indexed_closed_claim_excludes_unowned_payout_and_cold_rows(tmp_path, monkeypatch):
    runtime, clock, token = setup(tmp_path)
    owned = replace(token, open=False)
    try:
        runtime.add_tokens([owned, replace(owned, token_id="2", direction="NO")])
        runtime.business["claims"][owned.condition_id] = dict(
            state="CREDITED",
            token_id="1",
            condition_id=owned.condition_id,
            rights={"1": 100},
            payouts={"1": 1_000_000, "2": 0},
        )
        runtime.store.put("business", runtime.business)
        runtime.release_unmonitored()
        assert runtime.tokens == {"1": owned}
    finally:
        runtime.close()
    original = Store.decode_token_payload
    decoded = []

    def tracked(payload):
        row = original(payload)
        decoded.append(row["token_id"])
        return row

    monkeypatch.setattr(Store, "decode_token_payload", staticmethod(tracked))
    reopened = Runtime(tmp_path / "test.sqlite", clock=clock)
    try:
        assert reopened.tokens == {"1": owned}
        assert reopened.validate()["ok"]
        assert set(decoded) == {"1"}
        reopened.business["claims"][owned.condition_id]["protocol_version"] = "v2"
        assert not reopened.validate()["ok"]
    finally:
        reopened.close()


def test_replay_and_retention_cannot_disagree_about_order_identity(tmp_path):
    runtime, clock, token = setup(tmp_path)
    try:
        runtime.add_tokens([replace(token, token_id="2", direction="NO")])
        order = dict(event_id="event", token_id="1", side="BUY", terminal=True)
        runtime.store.save_intent("old", order)
        with pytest.raises(ValueError, match="合约元数据"):
            runtime.store.save_intent("old", dict(order, token_id="2"))
        assert runtime.store.intent("old") == order
        assert runtime.validate()["ok"]
        runtime.store.db.execute("UPDATE intents SET token_id='2' WHERE order_id='old'")
        assert not runtime.validate()["ok"]
        assert not asyncio.run(runtime.validate_async())["ok"]
    finally:
        runtime.close()
    with pytest.raises(ValueError, match="合约元数据"):
        Runtime(tmp_path / "test.sqlite", clock=clock)


@pytest.mark.parametrize("field", ["rights", "payouts", "unburned_rights"])
def test_claim_cannot_substitute_existing_opposite_token(tmp_path, field):
    runtime, clock, token = setup(tmp_path)
    try:
        runtime.book("1", [(15000, 100_000_000)], [(20000, 50_000_000)])
        runtime.start()
        runtime.pause()
        runtime.add_tokens([replace(token, token_id="2", direction="NO")])
        redemption = RedemptionService(runtime, None)
        redemption.identify(token, {"1": 0, "2": 1_000_000})
        assert runtime.validate()["ok"]
        claim = runtime.business["claims"][token.condition_id]
        claim[field] = {"2": 1_000_000 if field == "payouts" else claim["rights"]["1"]}
        runtime.store.put("business", runtime.business)
        assert not runtime.validate()["ok"]
        with pytest.raises(ValueError, match="结算权利"):
            runtime.start()
        assert runtime.status == "PAUSED" and len(runtime.store.intents()) == 1
    finally:
        runtime.close()
    with pytest.raises(ValueError, match="结算权利"):
        Runtime(tmp_path / "test.sqlite", clock=clock)
