"""Full TEST book and order semantics on busy quote paths."""

from dataclasses import asdict

import pytest

from pm_nautilus.books import Side
from pm_nautilus.rules import StopLoss, preview
from test_runtime import setup

SIZE = 100_000_000


def test_reordered_sizes_keep_publication_order_and_invalidate_version():
    side = Side({12_000: 1, 15_000: 2, 14_000: 3})
    old = side.version
    external = side.external
    side.update([(15_000, 7), (14_000, 4), (12_000, 9)])
    assert side.external is external
    assert side.available() == [(12_000, 9), (15_000, 7), (14_000, 4)]
    assert side.version != old and side.version == Side(dict(side.external)).version
    side.consume(15_000, 5)
    side.update([(12_000, 8), (14_000, 3), (15_000, 4)])
    assert side.consumed == {15_000: 4}
    side.update([(15_000, 7), (12_000, 0), (14_000, 3)])
    assert side.available() == [(15_000, 3), (14_000, 3)]
    side.update([(14_000, 0)])
    assert not side.consumed and not side.external


@pytest.mark.parametrize("best_only", [False, True])
def test_above_cap_avoids_depth_lists_and_preserves_quote_counters(
    tmp_path, monkeypatch, best_only
):
    r, _, t = setup(tmp_path)
    try:
        r.update_preferences({"maxBuyPriceCents": 3, "buyBestLevelOnly": best_only})
        r.quote_counts = {}
        bids, asks = [(20_000, SIZE)], [(31_000, SIZE), (40_000, SIZE)]
        r.book("1", bids, asks, drain=False)
        book = r.books["1"]

        def unexpected():
            pytest.fail("an above-cap quote rebuilt depth lists")

        with monkeypatch.context() as m:
            m.setattr(book.bid, "available", unexpected)
            m.setattr(book.ask, "available", unexpected)
            r.drain()
            r.evaluate(t.event_id)
        assert r.quote_counts == {"ASK_ABOVE_MAX": 1}
        assert r.evaluations[t.event_id] == ("NO_WINNER", None)
        # A preference change invalidates the rejected preview on the same book.
        r.preferences.maxBuyPriceCents = 4
        r.evaluate(t.event_id, dispatch=False)
        assert r.evaluations[t.event_id][0] == "READY"
        # Consumption and missing sides take priority over the price bound.
        r.preferences.maxBuyPriceCents = 3
        book.ask.consume(31_000, SIZE)
        r.evaluate(t.event_id, dispatch=False)
        book.bid.consume(20_000, SIZE)
        r.evaluate(t.event_id, dispatch=False)
        r.book("1", [], [(40_000, SIZE)])
        r.book("1", bids, [])
        assert r.quote_counts == {
            "ASK_ABOVE_MAX": 1 if best_only else 2,
            "QUOTE_PASS": 1,
            "ASK_MISSING": 3 if best_only else 1,
            "BID_MISSING": 1 if best_only else 2,
        }
        # Exactly on the cap must evaluate against full executable depth.
        r.book("1", bids, [(30_000, SIZE)])
        expected = preview(t, r.preferences, bids, [(30_000, SIZE)], 1_000_000, 1_000_000)
        assert expected and r.evaluations[t.event_id] == ("READY", expected)
    finally:
        r.close()


def test_disabled_stop_still_sells_and_legacy_rows_are_completed(tmp_path, monkeypatch):
    r, _, t = setup(tmp_path)
    try:
        r.update_preferences({"stopLossEnabled": False, "maxBuyPriceCents": 3})
        r.book("1", [(15_000, SIZE)], [(20_000, SIZE)])
        r.start()
        r.pause()
        cycle = r.business["cycles"][t.event_id]
        stop = cycle["stop"]
        del stop["last_version"]
        r.evaluate(t.event_id, dispatch=False)
        assert "last_version" not in stop
        r.evaluate(t.event_id)
        assert cycle["stop"] == asdict(StopLoss(**stop))

        def unexpected(_):
            pytest.fail("disabled stop hashed the bid side")

        monkeypatch.setattr(Side, "version", property(unexpected))
        r.book("1", [(2_000, SIZE)], [(20_000, SIZE)])
        assert t.event_id in r.business["cycles"]
        r.book("1", [(30_000, SIZE)], [(40_000, SIZE)])
        assert t.event_id not in r.business["cycles"]
        assert [i["kind"] for i in r.store.intents().values()] == ["BUY", "TARGET"]
    finally:
        r.close()
