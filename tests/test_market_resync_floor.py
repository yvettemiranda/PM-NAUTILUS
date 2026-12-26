"""A local resubscription must not briefly trade on known stale snapshots."""

import asyncio
from dataclasses import asdict

import pytest

from pm_nautilus.market import MarketService, PublicMarketHub
from test_market_efficiency import public_book
from test_market_feed import level, update
from test_runtime import setup


@pytest.fixture(params=[False, True], ids=["direct", "shared"])
def feed(tmp_path, request):
    runtime, _, token = setup(tmp_path)
    hub = PublicMarketHub() if request.param else None
    service = MarketService(runtime, hub=hub)
    source = hub or service
    if hub:
        hub.runtime.add_tokens([token])

    def deliver(message):
        return source.message(message, {token.token_id})

    async def close():
        await service.close()
        if hub:
            await hub.close()

    try:
        yield runtime, token, source, deliver
    finally:
        asyncio.run(close())
        runtime.close()


def test_waiting_changes_advance_floor_without_trading_or_requesting_again(feed):
    runtime, token, source, deliver = feed
    deliver(public_book(token, bid="0.001") | {"epoch": "a", "seq": 100})
    runtime.start()
    book = runtime.books["1"]
    revision = book.revision
    assert deliver(update(level(103, 20), level(105, 25))) == {"1"}
    for seq in (104, 107, 106, 107):
        assert deliver(update(level(seq, 50))) is None
    for seq in (100, 101, 103, 105, 106):
        assert deliver(public_book(token, timestamp=2000) | {"epoch": "a", "seq": seq}) is None
        assert not book.ready and not source.runtime.books["1"].ready
        assert book.revision == revision
        assert not runtime.store.intents()
    counts = source.feed.counts
    assert counts["sequenceGaps"] == 1 and counts["resyncFloorAdvances"] == 2
    assert counts["staleBooks"] == 5 and not counts["recoveredBooks"]
    deliver(public_book(token, timestamp=1020) | {"epoch": "a", "seq": 107})
    assert book.ready and runtime.store.intents()
    assert deliver(update(level(108, 55))) is None
    assert book.bid.external == {15_000: 55_000_000}
    assert counts["recoveredBooks"] == counts["sequenceGaps"] == 1


def test_delayed_epochs_do_not_undo_recovery_and_transport_disconnect_resets(feed):
    runtime, token, source, deliver = feed

    def snapshot(epoch, seq):
        return deliver(public_book(token) | {"epoch": epoch, "seq": seq})

    snapshot("a", 100)
    book = runtime.books["1"]
    assert deliver(update(level(1, 50, epoch="b"))) == {"1"}
    snapshot("a", 999)
    assert deliver(update(level(101, 30, epoch="a"))) is None
    assert not book.ready
    assert deliver(update(level(3, 30, epoch="b"))) is None
    snapshot("b", 2)
    assert not book.ready
    snapshot("b", 3)
    assert book.ready
    # A previously unseen publisher can establish a new epoch by snapshot.
    snapshot("c", 0)
    assert deliver(update(level(1, 42, epoch="c"))) is None
    snapshot("b", 4)
    snapshot("a", 102)
    assert deliver(update(level(5, 33, epoch="b"), level(2, 43, epoch="c"))) is None
    assert book.ready and book.bid.external == {15_000: 43_000_000}
    assert source.feed.counts["epochChanges"] == 1
    assert source.feed.counts["retiredDeltas"] == 2
    assert "_feed_retired_epochs" not in asdict(source.runtime.books["1"])
    assert deliver(update(level(4, 40, epoch="c"))) == {"1"}
    assert deliver(update(level(1, 30, epoch="d"))) is None
    snapshot("c", 6)
    assert not book.ready
    source.runtime.disconnect(["1"])
    snapshot("a", 1)
    assert book.ready and source.runtime.books["1"]._feed_cursor == ("a", 1)
    assert not source.runtime.books["1"]._feed_resync
    assert source.feed.counts["recoveredBooks"] == 1


def test_cached_snapshot_allows_return_to_original_epoch_then_real_transition(feed):
    runtime, token, source, deliver = feed
    deliver(public_book(token) | {"epoch": "a", "seq": 100})
    assert deliver(update(level(1, 50, epoch="b"))) == {"1"}
    book = runtime.books["1"]
    assert not book.ready
    # A cached snapshot cannot say which publisher is current. Even a
    # previously retired epoch can establish the next valid baseline.
    source.feed.resync_sent(source.runtime, {"1"})
    deliver(public_book(token, timestamp=1010))
    assert deliver(update(level(7, 45, epoch="a"))) is None
    assert book.ready and book.bid.external == {15_000: 45_000_000}
    assert source.runtime.books["1"]._feed_cursor == ("a", 7)
    assert deliver(update(level(2, 30, epoch="b"))) == {"1"}
    deliver(public_book(token) | {"epoch": "a", "seq": 101})
    assert not book.ready
    deliver(public_book(token) | {"epoch": "b", "seq": 2})
    assert deliver(update(level(8, 12, epoch="a"), level(3, 55, epoch="b"))) is None
    assert book.ready and book.bid.external == {15_000: 55_000_000}
    counts = source.feed.counts
    assert counts["recoveredBooks"] == counts["epochChanges"] == 2
    assert counts["staleBooks"] == counts["retiredDeltas"] == 1


def test_malformed_repeats_and_cached_unsequenced_subscription_snapshot(feed):
    runtime, token, source, deliver = feed
    deliver(public_book(token) | {"epoch": "a", "seq": 10})
    assert deliver(update(level(17, 30))) == {"1"}
    for _ in range(2):
        assert deliver(public_book(token) | {"epoch": "a", "seq": False}) is None
        assert deliver(update(level(None, 50))) is None
        assert deliver(update(level(19, 50, epoch=None))) is None
    deliver(public_book(token) | {"epoch": "a", "seq": 16})
    assert not runtime.books["1"].ready
    # A cached subscription snapshot may omit both cursor fields. The first
    # valid positive sequence establishes a new baseline, without a gap.
    source.feed.resync_sent(source.runtime, {"1"})
    deliver(public_book(token, timestamp=1010))
    assert deliver(update(level(2, 73))) is None
    assert runtime.books["1"].ready and runtime.books["1"].bid.external == {15_000: 73_000_000}
    assert source.feed.counts["sequenceGaps"] == source.feed.counts["recoveredBooks"] == 1
    assert source.feed.counts["invalidSequence"] == 0


@pytest.mark.parametrize("offset", [-600_000, -11, 0, 1])
def test_uncorrelated_book_never_erases_an_active_sequence(feed, offset):
    runtime, token, source, deliver = feed
    ts = 2_000_000
    deliver(public_book(token, timestamp=ts, ask="0.08") | {"epoch": "x", "seq": 100})
    book = runtime.books["1"]
    player = source.runtime.books["1"]
    before = (book.revision, book.timestamp, dict(book.ask.external), player._feed_cursor)
    deliver(public_book(token, timestamp=ts + offset))
    assert before == (book.revision, book.timestamp, book.ask.external, player._feed_cursor)
    assert deliver(update(level(120, 3, epoch="x"), at=ts + 40)) == {"1"}
    assert not book.ready
    # A same-socket cached book before resubscription is not a response.
    deliver(public_book(token, timestamp=ts + 45))
    assert not book.ready
    source.feed.resync_sent(source.runtime, {"1"})
    deliver(public_book(token, timestamp=ts + 39))
    assert not book.ready
    deliver(public_book(token, timestamp=ts + 45) | {"epoch": "x", "seq": 119})
    assert not book.ready
    deliver(public_book(token, timestamp=ts + 46) | {"epoch": "x", "seq": 120})
    assert book.ready and player._feed_cursor == ("x", 120)


def test_valid_contiguous_changes_survive_a_cached_book(feed):
    runtime, token, source, deliver = feed
    deliver(public_book(token, timestamp=1000, ask="0.08") | {"epoch": "a", "seq": 100})
    deliver(public_book(token, timestamp=999))
    assert deliver(update(level(101, 12), at=998)) is None
    book = runtime.books["1"]
    assert book.ready and book.ask.external == {80_000: 100_000_000}
    assert book.bid.external == {15_000: 12_000_000}
    assert source.runtime.books["1"]._feed_cursor == ("a", 101)
