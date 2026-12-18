"""A transient executable price inversion must not create synthetic round trips."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from pm_nautilus.books import Book
from pm_nautilus.market_availability import MarketUnavailable
from pm_nautilus.redemption import RedemptionService
from pm_nautilus.views import portfolio_view, token_view
from test_health_endpoint import owned_health_app, seed_held_market
from test_runtime import setup


def test_crossed_depth_excludes_consumed_levels_and_allows_equal_prices():
    b = Book()
    b.snapshot([(20_000, 8), (35_000, 3)], [(40_000, 5), (20_000, 6)], 1)
    assert b.crossed()
    b.bid.consume(35_000, 2)
    assert b.crossed()
    b.bid.consume(35_000, 1)
    assert not b.crossed()  # 2¢ against 2¢ is not inverted.
    b.delta("BID", [(35_000, 4)], 2)
    assert b.crossed()
    b.ask.consume(20_000, 6)
    assert not b.crossed()
    b.snapshot([(50_000, 8)], [], 3)
    assert not b.crossed()


def test_crossed_market_defers_entry_and_exit_until_next_coherent_quote(tmp_path):
    r, _, t = setup(tmp_path, fees=True)
    try:
        r.update_preferences({"orderAmount": "2", "maxBuyPriceCents": "3"})
        r.book("1", [(35_000, 100_000_000)], [(20_000, 55_000_000)])
        r.start()
        assert not r.store.intents() and r.cash() == 100_000_000
        assert not r.books["1"].ask.consumed
        with pytest.raises(MarketUnavailable):
            r.require_market_tradeable("1")
        r.book("1", [(15_000, 100_000_000)], [(20_000, 55_000_000)])
        assert r.business["cycles"]["event"]["quantity"] == 55_000_000
        r.pause()
        # Newly offered size at 2¢ makes the 3.5¢ bid inconsistent again.
        r.book("1", [(35_000, 100_000_000)], [(20_000, 56_000_000)])
        assert r.books["1"].ready and not r.market_can_trade("1")
        assert token_view(r, t)["currentSellPrice"] is None
        assert portfolio_view(r)[1]["unvaluedPositionCount"] == 1
        assert r.submit(t, "SELL", 55_000_000, 30_000) is None
        assert len(r.store.intents()) == 1 and r.business["realized"] == 0
        r.book("1", [(35_000, 100_000_000)], [(40_000, 56_000_000)])
        assert len(r.store.intents()) == 2 and not r.business["cycles"]
        assert r.cash() == 100_707_580 and r.validate()["ok"]
    finally:
        r.close()


def test_crossed_quote_neither_arms_stop_nor_prevents_confirmed_settlement(tmp_path):
    r, _, t = setup(tmp_path)
    try:
        r.book("1", [(90_000, 100_000_000)], [(100_000, 10_000_000)])
        r.start()
        r.book("1", [(30_000, 100_000_000)], [(20_000, 20_000_000)])
        assert r.business["cycles"]["event"]["stop"]["state"] == "WATCHING"
        service = RedemptionService(r, None)
        service.identify(t, {"1": 1_000_000, "2": 0})
        claim = r.business["claims"][t.condition_id]

        async def settle():
            for _ in range(3):
                await service.advance(claim)

        asyncio.run(settle())
        assert claim["state"] == "CREDITED"
        assert r.cash() == 109_000_000 and r.validate()["ok"]
        assert len(r.store.intents()) == 2
    finally:
        r.close()


def test_health_reports_inverted_position_until_quote_recovers(tmp_path):
    app, t = owned_health_app(tmp_path)
    with TestClient(app) as client:
        client.portal.call(seed_held_market, app, t)

        def refresh(ask):
            r = app.state.runtimes["TEST"]
            r.market_availability.clear()
            r.book(t.token_id, [(19_000, 100_000_000)], [(ask, 55_000_000)])

        for ask, expected in ((18_000, 1), (21_000, 0)):
            client.portal.call(refresh, ask)
            state = client.get("/api/health").json()["marketData"]["TEST"]
            assert state["notReadyPositionCount"] == expected
            assert state["status"] == ("recovering" if expected else "ok")
