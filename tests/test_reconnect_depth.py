"""Fast public snapshots must preserve shadow depth, order and change detection."""

from random import Random

import pytest

from pm_nautilus.books import Book, Side


def test_snapshot_checks_both_sides_once_and_rejects_bad_asks(monkeypatch):
    seen = []
    validate = Side.validate

    def checked(levels):
        seen.append(levels)
        return validate(levels)

    monkeypatch.setattr(Side, "validate", staticmethod(checked))
    b = Book()
    bids, asks = [(10_000, 10)], [(20_000, 5)]
    assert b.snapshot(bids, asks, 5)
    assert seen == [bids, asks]
    b.ask.consume(20_000, 3)
    b.disconnect()
    with pytest.raises(ValueError):
        b.snapshot([(11_000, 9)], [(22_000, -1)], 6)
    assert b.bid.external == dict(bids)
    assert b.ask.consumed == {20_000: 3}
    assert not b.ready and b.revision == 1
    assert b.snapshot(bids, asks, 4)
    assert b.ready and b.revision == 2 and b.ask.available() == [(20_000, 2)]


@pytest.mark.parametrize("with_shadow", [False, True])
def test_snapshot_and_delta_preserve_reference_level_order_and_consumption(with_shadow):
    rng = Random(812)
    actual = Side()
    depth, shadow = {}, {}
    for _ in range(300):
        if with_shadow and depth:
            price = rng.choice(list(depth))
            amount = rng.randint(0, depth[price] - shadow.get(price, 0))
            actual.consume(price, amount)
            shadow[price] = shadow.get(price, 0) + amount
        # Include zeroes, repeated prices, reordered and duplicate snapshots.
        snapshot = rng.choice([True, False])
        levels = [(rng.randrange(1, 32) * 1000, rng.randrange(0, 12)) for _ in range(24)]
        if snapshot and rng.random() < 0.4:
            levels = list(reversed(depth.items()))
        before = actual.version
        previous = dict(depth)
        actual.update(levels, snapshot)
        incoming = dict(levels)
        prices = depth.keys() | incoming.keys() if snapshot else incoming
        for price in prices:
            qty = incoming.get(price, 0)
            kept = min(shadow.get(price, 0), qty)
            if kept:
                shadow[price] = kept
            else:
                shadow.pop(price, None)
            if qty:
                depth[price] = qty
            else:
                depth.pop(price, None)
        assert list(actual.external.items()) == list(depth.items())
        assert list(actual.consumed.items()) == list(shadow.items())
        assert (before == actual.version) == (previous == depth)
