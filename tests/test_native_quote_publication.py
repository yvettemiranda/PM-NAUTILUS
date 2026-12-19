"""Check every native callback, including the order and flags of every level."""

from random import Random
from unittest.mock import Mock

from nautilus_trader.model.data import OrderBookDeltas

from pm_nautilus import native
from pm_nautilus.config import micros
from test_runtime import setup


def check_message(batch, iid, timestamp, expected):
    message = OrderBookDeltas.to_dict(batch)
    assert message["instrument_id"] == str(iid)
    assert len(message["deltas"]) == len(expected)
    for index, row in enumerate(message["deltas"]):
        order = row["order"]
        assert row["instrument_id"] == str(iid)
        assert row["ts_event"] == row["ts_init"] == timestamp
        assert row["sequence"] == order["order_id"] == 0
        last = index == len(expected) - 1 and row["action"] != "CLEAR"
        assert row["flags"] == (128 if last else 0)
        assert (
            row["action"],
            order["side"],
            micros(order["price"]),
            micros(order["size"]),
        ) == expected[index]


def test_snapshot_callbacks_match_original_sorted_union_and_full_fallback(tmp_path):
    r, _, token = setup(tmp_path)
    iid = native.instrument_id(token)
    received = []
    r.native.bus.subscribe("data.book.deltas.*", received.append)
    b = r.books[token.token_id]
    rng = Random(173)

    def levels(start):
        return [
            (p * 1000, rng.randrange(4) * 1_000_000)
            for p in rng.sample(range(start, start + 12), rng.randrange(13))
        ]

    try:
        for i in range(200):
            if i % 13 == 0:
                r.disconnect([token.token_id])
            ready = b.ready
            prev = (dict(b.bid.external), dict(b.ask.external))
            bids, asks = levels(10), levels(30)
            if i % 3 == 0:
                bids = list(reversed(prev[0].items()))
            if i % 5 == 0:
                asks = list(reversed(prev[1].items()))
            r.book(token.token_id, bids, asks, i + 1, drain=False)
            assert len(received) == i + 1
            assert b._native_revision == b.revision
            sides = (("BUY", prev[0], b.bid.external), ("SELL", prev[1], b.ask.external))
            expected = []
            if ready:
                for side, old, current in sides:
                    for p in sorted(old.keys() | current.keys()):
                        q = current.get(p, 0)
                        if q != old.get(p, 0):
                            expected.append(("UPDATE" if q else "DELETE", side, p, q))
            if not expected:
                expected = [("CLEAR", "NO_ORDER_SIDE", 0, 0)]
                for side, _, current in sides:
                    expected.extend(("ADD", side, p, q) for p, q in current.items())
            check_message(received[-1], iid, i + 1, expected)
        assert not r.store.intents()
    finally:
        r.close()


def test_delta_registration_hooks_eviction_and_duplicate_levels(tmp_path, monkeypatch):
    r, _, t = setup(tmp_path)
    n = r.native
    iid = native.instrument_id(t)
    received = []
    n.bus.subscribe("data.book.deltas.*", received.append)
    try:
        assert n.ensure_instrument(t) is None
        r.book(t.token_id, [(11_000, 20)], [(40_000, 8)], 100, drain=False)
        b = r.books[t.token_id]
        parse = Mock(wraps=native.instrument_id)
        monkeypatch.setattr(native, "instrument_id", parse)
        assert b.delta("ASK", [(40_000, 0)], 101)
        n.feed_delta(t, b, "ASK", [(40_000, 0)])
        parse.assert_called_once_with(t)
        check_message(received[-1], iid, 101, [("DELETE", "SELL", 40_000, 0)])
        n.cache.purge_instrument(iid)
        del r.instrument_tokens[str(iid)]
        custom = Mock(wraps=n.ensure_instrument)
        monkeypatch.setattr(n, "ensure_instrument", custom)
        rows = [(19_000, 15), (11_000, 0), (19_000, 21)]
        assert b.delta("BID", rows, 102)
        n.feed_delta(t, b, "BID", iter(rows))
        custom.assert_called_once_with(t)
        assert n.cache.instrument(iid) is not None
        assert r.instrument_tokens[str(iid)] == t.token_id
        check_message(
            received[-1], iid, 102, [("UPDATE", "BUY", 19_000, 21), ("DELETE", "BUY", 11_000, 0)]
        )
        n.feed(t, b)
        assert custom.call_count == 2
        assert len(received) == 4
        check_message(
            received[-1], iid, 102, [("CLEAR", "NO_ORDER_SIDE", 0, 0), ("ADD", "BUY", 19_000, 21)]
        )
    finally:
        r.close()
