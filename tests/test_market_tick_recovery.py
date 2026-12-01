"""Isolated tick changes, delayed discovery and restart use controlled public data."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from pm_nautilus.market import MarketService, PublicMarketHub, normalize
from test_market import category_response, event
from test_market_efficiency import public_book
from test_runtime import setup


def tick(token, new_tick, at, **fields):
    return dict(
        event_type="tick_size_change",
        asset_id=token.token_id,
        market=token.condition_id,
        timestamp=str(at),
        new_tick_size=new_tick,
        **fields,
    )


def test_quarantine_routes_new_control_but_rejects_delayed_and_duplicate_frames(tmp_path):
    async def run():
        runtime, clock, _ = setup(tmp_path)
        tokens = normalize(event())
        t = tokens[0]
        clock.set_time(t.opened_ns + 86_400_000_000_000)
        runtime.add_tokens(tokens)
        hub = PublicMarketHub()
        hub.sync_subscriptions = AsyncMock()
        service = MarketService(runtime, hub=hub)
        hub.runtime.add_tokens(tokens)
        try:
            allowed = {t.token_id}
            hub.message(public_book(t, timestamp=100), allowed)
            assert hub.message(tick(t, "0.0025", 200), allowed) == t.token_id
            assert service.unsupported_ticks[t.token_id] == 2500
            for frame in (
                tick(t, "0.01", 150),
                tick(t, "0.001", 200),
                tick(t, "0.01", 210, old_tick_size="0.001"),
            ):
                assert hub.message(frame, allowed) is None
                assert hub.unsupported_ticks == service.unsupported_ticks == {t.token_id: 2500}
            assert hub.message(tick(t, "0.01", 220, old_tick_size="0.0025"), allowed) == t.token_id
            assert not hub.unsupported_ticks and not service.unsupported_ticks
            assert runtime.tokens[t.token_id].tick == 10_000
            assert hub.message(tick(t, "0.0025", 215), allowed) is None
            hub.message(public_book(t, timestamp=220, bid="0.01", ask="0.02"), allowed)
            assert not hub.runtime.books[t.token_id].ready
            hub.message(public_book(t, timestamp=221, bid="0.015", ask="0.02"), allowed)
            assert not hub.runtime.books[t.token_id].ready
            hub.message(public_book(t, timestamp=222, bid="0.01", ask="0.02"), allowed)
            assert hub.runtime.books[t.token_id].ready
            assert hub.message(tick(t, "0.01", 222), allowed) is None
            assert hub.runtime.books[t.token_id].ready
        finally:
            await service.close()
            await hub.close()
            runtime.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "proof_tick,proof_time,same_token_change,restore",
    [
        ("0.0025", 350, False, False),
        ("0.001", 190, False, False),
        ("0.001", 350, False, True),
        ("0.001", 350, True, False),
    ],
)
def test_restarted_quarantine_requires_new_clob_proof_and_is_independent_of_other_ticks(
    tmp_path, proof_tick, proof_time, same_token_change, restore
):
    async def run():
        payload = event()
        a, b = normalize(payload)
        proof_started, finish_proof = asyncio.Event(), asyncio.Event()

        async def handler(request):
            category = category_response(request)
            if category is not None:
                return category
            if request.url.path == "/book":
                if request.url.params["token_id"] == b.token_id:
                    return httpx.Response(
                        200,
                        json={
                            "asset_id": b.token_id,
                            "market": b.condition_id,
                            "timestamp": "400",
                            "tick_size": "0.01",
                        },
                    )
                assert request.url.params["token_id"] == a.token_id
                proof_started.set()
                await finish_proof.wait()
                return httpx.Response(
                    200,
                    json={
                        "asset_id": a.token_id,
                        "market": a.condition_id,
                        "timestamp": str(proof_time),
                        "tick_size": proof_tick,
                    },
                )
            return httpx.Response(200, json={"events": [payload]})

        runtime, clock, _ = setup(tmp_path)
        clock.set_time(a.opened_ns + 86_400_000_000_000)
        runtime.add_tokens([a, b])
        old_service = MarketService(runtime)
        old_service.message(tick(a, "0.0025", 200), {a.token_id})
        await old_service.close()
        hub = PublicMarketHub(httpx.MockTransport(handler))
        hub.sync_subscriptions = AsyncMock()
        service = MarketService(runtime, hub=hub)
        hub.runtime.add_tokens([runtime.tokens[a.token_id], b])
        try:
            pending = asyncio.create_task(service.scan())
            await asyncio.wait_for(proof_started.wait(), 1)
            hub.message(tick(b, "0.01", 310), {b.token_id})
            if restore:
                assert a.token_id not in runtime.monitored
                runtime.books[a.token_id].snapshot(
                    [(10_000, 5_000_000)], [(20_000, 5_000_000)], 100
                )
                assert runtime.books[a.token_id].ready
            if same_token_change:
                hub.message(tick(a, "0.005", 360), {a.token_id})
            finish_proof.set()
            await pending
            assert (a.token_id not in service.unsupported_ticks) is restore
            assert (a.token_id not in hub.unsupported_ticks) is restore
            assert runtime.tokens[a.token_id].open is restore
            assert runtime.tokens[b.token_id].tick == 10_000
            assert not runtime.books[a.token_id].ready
            if restore:
                hub.message(public_book(a, timestamp=300), {a.token_id})
                assert not runtime.books[a.token_id].ready
                hub.message(public_book(a, timestamp=351), {a.token_id})
                assert runtime.books[a.token_id].ready
            # A later Gamma scan can still lag B's control. Its current CLOB
            # book confirms that a rollback to Gamma's stale grid is incorrect.
            hub.discovered_at = None
            await service.scan()
            assert runtime.tokens[b.token_id].tick == 10_000
        finally:
            await service.close()
            await hub.close()
            runtime.close()

    asyncio.run(run())
