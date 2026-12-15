"""Passive public notices retain validation and only skip standard TEST fanout."""

import asyncio
import sys
from unittest.mock import Mock

import pytest

from pm_nautilus.market import MarketService, PublicMarketHub
from test_test_optimization_equivalence import DAY, book_message, semantic_state
from test_test_quotes import worlds


pytestmark = pytest.mark.usefixtures("paused_full_feed")
PASSIVE = ("best_bid_ask", "last_trade_price")


def fanout(world, msg, ids):
    # Observe the real path without replacing a method and disabling the optimization.
    delivered = []
    code = MarketService.message.__code__

    def observe(frame, event, _arg):
        if event == "call" and frame.f_code is code:
            delivered.append(frame.f_locals["self"])

    previous = sys.getprofile()
    try:
        sys.setprofile(observe)
        assert world.hub.message(msg, ids) is None
    finally:
        sys.setprofile(previous)
    return delivered


def test_only_passive_test_notices_skip_delivery_even_with_pending_work(tmp_path):
    async def run():
        async with worlds(tmp_path, count=2) as (pair, tokens):
            world = pair[1]
            ids = {str(i) for i in range(1, 201)}
            token = tokens[0]
            world.hub.message(book_message(token, DAY) | {"epoch": "e", "seq": 3}, ids)
            for runtime in world.runtimes:
                runtime.dirty.add(token.event_id)
                runtime._candidate_backlog.add("pending")
            before = [semantic_state(r) for r in world.runtimes]
            for kind in PASSIVE:
                msg = dict(
                    event_type=kind,
                    asset_id=token.token_id,
                    market=token.condition_id,
                    timestamp="123",
                    epoch="other",
                    seq=80,
                )
                assert fanout(world, msg, ids) == []
            assert [semantic_state(r) for r in world.runtimes] == before
            assert world.hub.runtime.books[token.token_id]._feed_cursor == ("e", 3)
            assert all(token.event_id in r.dirty for r in world.runtimes)
            assert all("pending" in r._candidate_backlog for r in world.runtimes)
            # Even an empty price_change must keep its strategy drain.
            for kind in ("unknown", "price_change"):
                delivered = fanout(world, {"event_type": kind, "price_changes": []}, ids)
                assert set(delivered) == set(world.services)

    asyncio.run(run())


def test_passive_timestamps_keep_original_checks_and_conversion_calls(tmp_path):
    async def run():
        async with worlds(tmp_path, count=2) as (pair, _):
            world = pair[1]
            for kind in PASSIVE:
                for timestamp in ("bad", None, [], float("inf")):
                    msg = dict(event_type=kind, timestamp=timestamp)
                    with pytest.raises((TypeError, ValueError, OverflowError)) as original:
                        PublicMarketHub.message(world.hub, msg, {"1"})
                    with pytest.raises(type(original.value)) as optimized:
                        world.hub.message(msg, {"1"})
                    assert str(original.value) == str(optimized.value)
                # A custom timestamp may have side effects at each consumer.
                conversions = []

                class Timestamp:
                    def __int__(self):
                        conversions.append(1)
                        return 123

                world.hub.message(dict(event_type=kind, timestamp=Timestamp()), {"1"})
                assert len(conversions) == 1 + len(world.services)

    asyncio.run(run())


def test_live_mix_keeps_original_dispatch_for_all_consumers(tmp_path):
    async def run():
        async with worlds(tmp_path, count=2, live=True) as (pair, _):
            world = pair[1]
            for kind in PASSIVE:
                delivered = fanout(world, {"event_type": kind}, {"1"})
                assert set(delivered) == set(world.services)
            world.live.client._submit_order.assert_not_awaited()
            world.live.client._cancel_order.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("hook", ["message", "desired_subscription_ids", "_consumer_allowed"])
def test_custom_hooks_keep_side_effects(tmp_path, monkeypatch, hook):
    async def run():
        async with worlds(tmp_path, count=1) as (pair, _):
            world = pair[1]
            owner = world.hub if hook == "_consumer_allowed" else world.services[0]
            spy = Mock(wraps=getattr(owner, hook))
            monkeypatch.setattr(owner, hook, spy)
            for kind in PASSIVE:
                world.hub.message({"event_type": kind}, {"1"})
            assert spy.call_count == len(PASSIVE)

    asyncio.run(run())
