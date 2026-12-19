import asyncio
import pytest
from test_runtime import setup
from pm_nautilus.redemption import RedemptionService
from pm_nautilus.views import dashboard
from pm_nautilus.strategy import Runtime


@pytest.mark.parametrize("payout", [0, 500_000, 1_000_000])
def test_settlement_has_separate_receivable_and_cash(tmp_path, payout):
    r, clock, t = setup(tmp_path)
    r.book("1", [(15000, 100_000_000)], [(20000, 50_000_000)])
    r.start()
    r.pause()
    s = RedemptionService(r, None)
    s.identify(t, {"1": payout, "2": 1_000_000 - payout})
    claim = r.business["claims"][t.condition_id]
    assert r.cash() == 99_000_000
    assert not dashboard(r)["positions"]
    assert r.validate()["ok"]
    asyncio.run(s.advance(claim))
    assert claim["state"] == "CONFIRMED" and r.cash() == 99_000_000
    r.close()
    r = Runtime(tmp_path / "test.sqlite", clock=clock)
    claim = r.business["claims"][t.condition_id]
    s = RedemptionService(r, None)
    asyncio.run(s.advance(claim))
    assert claim["state"] == "CREDITED"
    assert r.cash() == 99_000_000 + 50 * payout
    assert r.validate()["ok"]
    assert not r.business["cycles"]
    asyncio.run(s.advance(claim))
    assert r.cash() == 99_000_000 + 50 * payout
    r.close()


@pytest.mark.parametrize(
    "change",
    [
        {"rights": {"1": 40_000_000}, "amount": 40_000_000},
        {"rights": {"1": 51_000_000}, "amount": 51_000_000},
        {"amount": 49_999_999},
        {"cost": 1_000_001},
        {"payouts": {"1": 1_000_000, "2": 1}},
        {"payouts": {"1": 999_999, "2": True}, "amount": 49_999_950},
        {"payouts": {"1": 0, "2": 1_000_000}},
        {"event_id": "wrong"},
        {"generation": "wrong"},
        {"state": "FAILED"},
    ],
)
def test_inconsistent_test_claim_cannot_write_a_fill_or_survive_restart(tmp_path, change):
    r, clock, token = setup(tmp_path)
    try:
        r.book("1", [(15_000, 100_000_000)], [(20_000, 50_000_000)])
        r.start()
        r.pause()
        service = RedemptionService(r, None)
        service.identify(token, {"1": 1_000_000, "2": 0})
        claim = r.business["claims"][token.condition_id]
        asyncio.run(service.advance(claim))
        assert claim["state"] == "CONFIRMED" and r.validate()["ok"]
        before = r.cash(), len(r.store.events()), len(r.store.intents())
        claim.update(change)
        r.store.put("business", r.business)
        assert not r.validate()["ok"]
        with pytest.raises(ValueError, match="结算权利"):
            r.settlement_fill(claim)
        assert before == (r.cash(), len(r.store.events()), len(r.store.intents()))
        assert r.business["cycles"]["event"]["quantity"] == 50_000_000
    finally:
        r.close()
    with pytest.raises(ValueError, match="结算权利"):
        Runtime(tmp_path / "test.sqlite", clock=clock)


def test_fractional_claim_requires_current_confirmation_and_truncates_once(tmp_path):
    r, clock, token = setup(tmp_path)
    try:
        r.book("1", [(15_000, 100_000_000)], [(20_000, 12_345_678)])
        r.start()
        r.pause()
        service = RedemptionService(r, None)
        service.identify(token, {"1": 333_333, "2": 666_667})
        claim = r.business["claims"][token.condition_id]
        with pytest.raises(ValueError, match="尚未确认"):
            r.settlement_fill(claim)
        asyncio.run(service.advance(claim))
        cash = r.cash()
        assert claim["amount"] == 12_345_678 * 333_333 // 1_000_000
    finally:
        r.close()
    reopened = Runtime(tmp_path / "test.sqlite", clock=clock)
    try:
        with pytest.raises(ValueError, match="结算权利"):
            reopened.settlement_fill(claim)
        restored = reopened.business["claims"][token.condition_id]
        reopened.settlement_fill(restored)
        reopened.settlement_fill(restored)
        assert reopened.cash() == cash + claim["amount"]
        assert not reopened.business["cycles"]
        assert reopened.validate()["ok"]
    finally:
        reopened.close()


def test_committed_settlement_replays_once_after_projection_failure(tmp_path, monkeypatch):
    import sqlite3

    from nautilus_trader.model.events import OrderFilled

    r, clock, token = setup(tmp_path)
    try:
        r.book("1", [(15_000, 100_000_000)], [(20_000, 50_000_000)])
        r.start()
        r.pause()
        service = RedemptionService(r, None)
        service.identify(token, {"1": 1_000_000, "2": 0})
        claim = r.business["claims"][token.condition_id]
        asyncio.run(service.advance(claim))
        project = r._project_transaction

        def fail(seq, event, intent, t):
            if isinstance(event, OrderFilled):
                raise sqlite3.OperationalError("interrupted")
            return project(seq, event, intent, t)

        monkeypatch.setattr(r, "_project_transaction", fail)
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            r.settlement_fill(claim)
        assert r.store.get("business")["claims"][token.condition_id]["state"] == "CONFIRMED"
    finally:
        r.close()
    reopened = Runtime(tmp_path / "test.sqlite", clock=clock)
    try:
        restored = reopened.business["claims"][token.condition_id]
        assert restored["state"] == "CREDITED"
        asyncio.run(RedemptionService(reopened, None).advance(restored))
        assert reopened.cash() == 149_000_000 and len(reopened.store.intents()) == 2
        assert not reopened.business["cycles"]
        assert reopened.validate()["ok"]
    finally:
        reopened.close()


def test_legacy_summary_without_token_is_only_valid_if_already_credited(tmp_path):
    r, clock, token = setup(tmp_path)
    try:
        r.business["claims"][token.condition_id] = {"state": "CREDITED", "amount": 0}
        r.store.put("business", r.business)
    finally:
        r.close()
    path = tmp_path / "test.sqlite"
    reopened = Runtime(path, clock=clock)
    try:
        assert reopened.validate()["ok"]
        reopened.business["claims"][token.condition_id]["state"] = "CONFIRMED"
        reopened.store.put("business", reopened.business)
        assert not reopened.validate()["ok"]
    finally:
        reopened.close()
    with pytest.raises(ValueError, match="合约元数据引用"):
        Runtime(path, clock=clock)
