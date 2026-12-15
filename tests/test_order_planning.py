from copy import deepcopy
from dataclasses import FrozenInstanceError

import pytest

from pm_nautilus.order_planning import entry_order, exit_order
from test_runtime import setup


def test_entry_and_target_preview_do_not_reserve_or_submit(tmp_path):
    r, _, t = setup(tmp_path)
    try:
        r.update_preferences({"maxBuyPriceCents": 3})
        r.book("1", [(15000, 100_000_000)], [(20000, 50_000_000)])
        initial_cash = r.cash()
        r.evaluate(t.event_id, dispatch=False)
        status, winner = r.evaluations[t.event_id]
        assert status == "READY"
        plan = entry_order(winner, r.preferences.max_price, r.preferences.budget)
        assert (plan.limit, plan.execution_limit) == (30000, 20000)
        with pytest.raises(FrozenInstanceError):
            plan.cash = 0
        assert not r.store.intents() and r.cash() == initial_cash
        r.start()
        r.pause()
        (intent,) = r.store.intents().values()
        for field in ("side", "kind", "limit", "execution_limit", "quantity", "cash"):
            assert getattr(plan, field) == intent[field]
        before = deepcopy(r.business)
        changes = r.store.db.total_changes
        bids = [(90000, 100_000_000)]
        r.book("1", bids, [(100000, 100_000_000)], drain=False)
        r.evaluate(t.event_id, dispatch=False)
        sale = exit_order(
            t, bids, stopping=False, quantity=plan.quantity, targets=r.business["targets"].values()
        )
        assert sale.kind == "TARGET" and sale.targets == tuple(before["targets"])
        assert r.business == before and len(r.store.intents()) == 1
        assert r.store.db.total_changes == changes + 1  # only the depth checkpoint
        r.drain()
        sell = next(v for v in r.store.intents().values() if v["side"] == "SELL")
        assert (sell["quantity"], sell["limit"], sell["targets"]) == (
            sale.quantity,
            sale.limit,
            list(sale.targets),
        )
    finally:
        r.close()


def test_stop_plan_uses_entire_position_and_worst_nonempty_bid(tmp_path):
    r, _, t = setup(tmp_path)
    try:
        quantity = 50_000_000
        assert exit_order(t, [], stopping=True, quantity=quantity, targets=[]) is None
        plan = exit_order(
            t,
            [(1000, 0), (20000, 10_000_000), (15000, 25_000_000)],
            stopping=True,
            quantity=quantity,
            targets=[],
        )
        assert (plan.kind, plan.quantity, plan.limit, plan.targets) == ("STOP", quantity, 15000, ())
    finally:
        r.close()
