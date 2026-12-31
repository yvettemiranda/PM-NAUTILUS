"""Gamma request admission, shared backoff and settlement continuity."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from pm_nautilus.gamma_http import GammaHttp
from pm_nautilus.market import CLOB_BOOK, EVENTS_KEYSET, GAMMA, TAGS, MarketService, PublicMarketHub
from pm_nautilus.redemption import RedemptionService
from test_redemption_scheduling import two_holdings, unclosed
from test_runtime import setup


@pytest.fixture
def clock(monkeypatch):
    timer = SimpleNamespace(now=100.0)

    async def wait(delay):
        timer.now += delay + 0.000001
        await asyncio.sleep(0)

    monkeypatch.setattr("pm_nautilus.gamma_http.monotonic", lambda: timer.now)
    monkeypatch.setattr("pm_nautilus.gamma_http.sleep", wait)
    return timer


def test_window_includes_discovery_and_settlement_without_starvation(clock, tmp_path):
    async def run():
        starts = []

        def handle(request):
            starts.append((clock.now, request.url.path))
            return httpx.Response(200, json={})

        runtime, _, _ = setup(tmp_path)
        hub = PublicMarketHub(httpx.MockTransport(handle))
        service = MarketService(runtime, hub=hub)

        async def worker(client, url, n):
            for _ in range(n):
                await client.get(url)

        try:
            assert service.gamma is hub.gamma
            await asyncio.gather(
                *(worker(service, f"{GAMMA}/markets/{i}", 118) for i in range(4)),
                worker(hub, EVENTS_KEYSET, 135),
            )
            assert len(starts) == 607
            assert all(starts[i + 184][0] - t >= 10 for i, (t, _) in enumerate(starts[:-184]))
            assert {path for _, path in starts[:10]} == {
                "/events/keyset",
                *(f"/markets/{i}" for i in range(4)),
            }
            stats = hub.gamma.diagnostics()
            assert stats["requests"] == len(starts)
            assert stats["waitCount"] > 0 and stats["waitMs"] > 0
        finally:
            await service.close()
            await hub.close()
            runtime.close()

    asyncio.run(run())


def test_429_propagates_to_tags_and_scans_but_not_clob(clock, tmp_path):
    async def run():
        def handle(request):
            if request.url.path.startswith("/markets/"):
                return httpx.Response(429, headers={"Retry-After": "3"})
            if request.url.path.startswith("/tags/"):
                return httpx.Response(503)
            return httpx.Response(200, json={})

        runtime, _, _ = setup(tmp_path)
        hub = PublicMarketHub(httpx.MockTransport(handle))
        service = MarketService(runtime, hub=hub)
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await service.get(f"{GAMMA}/markets/sensitive")
            stats = hub.gamma.diagnostics()
            assert stats["rateLimited"] == stats["httpErrors"] == 1
            assert stats["lastErrorSource"] == "settlement"
            assert stats["lastHttpStatus"] == 429 and stats["lastErrorAt"]
            assert "sensitive" not in str(stats) and "https" not in str(stats)
            assert stats["cooldownSeconds"] == 3 and stats["requestsPerSecond"] == 9
            await service.get(CLOB_BOOK, token_id="1")
            assert clock.now == 100 and hub.gamma.diagnostics()["requests"] == 1
            with pytest.raises(httpx.HTTPStatusError):
                await hub.get(TAGS)
            assert clock.now == pytest.approx(103)
            await hub.discovery_page()
            assert clock.now >= 103 + 1 / 9
            stats = hub.gamma.diagnostics()
            assert stats["rateLimited"] == 1 and stats["httpErrors"] == 2
            assert stats["lastHttpStatus"] == 503 and stats["lastErrorSource"] == "categories"
            assert stats["cooldownSeconds"] == 0
            clock.now += 31
            await hub.discovery_page()
            assert hub.gamma.diagnostics()["requestsPerSecond"] == 18
        finally:
            await service.close()
            await hub.close()
            runtime.close()

    asyncio.run(run())


def test_multiple_inflight_limits_count_once_per_window_and_cooldown_is_bounded(clock):
    async def run():
        gamma = GammaHttp()
        for penalty in (0.5, 1, 2, 4, 5, 5):
            start = clock.now
            for _ in range(4):
                gamma.observe("discovery", httpx.Response(429))
            if penalty == 0.5:
                assert gamma.diagnostics()["requestsPerSecond"] == 9
            await gamma.acquire()
            assert clock.now - start == pytest.approx(penalty, abs=0.00001)
        stats = gamma.diagnostics()
        assert stats["rateLimited"] == 24
        assert stats["requestsPerSecond"] == 3
        assert stats["lastErrorSource"] == "discovery"

    asyncio.run(run())


@pytest.mark.parametrize("retry_after,expected", [(12, 12), (900, 30)])
def test_long_server_cooldown_is_shared_and_bounded(clock, retry_after, expected):
    async def run():
        gamma = GammaHttp()
        gamma.observe("discovery", httpx.Response(429, headers={"Retry-After": str(retry_after)}))
        assert gamma.diagnostics()["cooldownSeconds"] == expected
        await gamma.acquire()
        assert clock.now == pytest.approx(100 + expected)

    asyncio.run(run())


def test_page_deadline_includes_waiting_for_another_workers_cooldown(tmp_path, monkeypatch):
    async def run():
        runtime, _, _ = setup(tmp_path)
        service = MarketService(
            runtime, httpx.MockTransport(lambda _: pytest.fail("unexpected GET"))
        )
        try:
            monkeypatch.setattr("pm_nautilus.market.DISCOVERY_PAGE_SECONDS", 0.02)
            service.gamma.observe("settlement", httpx.Response(429, headers={"Retry-After": "20"}))
            with pytest.raises(httpx.ReadTimeout):
                await asyncio.wait_for(service.discovery_page(), 1)
            assert service.gamma.diagnostics()["requests"] == 0
        finally:
            await service.close()
            runtime.close()

    asyncio.run(run())


def test_cancelled_waiter_and_stuck_request_do_not_block_other_reads(tmp_path, monkeypatch):
    async def run():
        started, sleeping = asyncio.Event(), asyncio.Event()

        async def handle(request):
            if request.url.path.startswith("/markets/"):
                started.set()
                await asyncio.Event().wait()
            return httpx.Response(200, json={})

        async def sleep(delay):
            sleeping.set()
            await asyncio.Event().wait()

        runtime, _, _ = setup(tmp_path)
        service = MarketService(runtime, httpx.MockTransport(handle))
        first = asyncio.create_task(service.get(f"{GAMMA}/markets/one"))
        try:
            await asyncio.wait_for(started.wait(), 1)
            assert await asyncio.wait_for(service.discovery_page(), 1) == {}
            monkeypatch.setattr("pm_nautilus.gamma_http.sleep", sleep)
            service.gamma.observe("settlement", httpx.Response(429))
            waiting = asyncio.create_task(service.get(TAGS))
            await asyncio.wait_for(sleeping.wait(), 1)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            monkeypatch.setattr("pm_nautilus.gamma_http.sleep", asyncio.sleep)
            assert await asyncio.wait_for(service.discovery_page(), 2) == {}
            assert service.gamma.diagnostics()["requests"] == 3
        finally:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            await service.close()
            runtime.close()

    asyncio.run(run())


def test_limited_round_rotates_unqueried_markets_and_does_not_fake_failures(tmp_path):
    async def run():
        runtime, first, second = two_holdings(tmp_path)
        calls = []

        async def get(url):
            calls.append(url.rsplit("/", 1)[-1])
            if len(calls) <= 2:
                httpx.Response(429, request=httpx.Request("GET", url)).raise_for_status()
            return unclosed(first if url.endswith(first.market_id) else second)

        market = SimpleNamespace(get=get)
        service = RedemptionService(runtime, market)
        try:
            await service.run_once()
            assert len(calls) == 1
            assert market.resolution_status["affectedMarketCount"] == 1
            assert market.resolution_status["pendingQueryCount"] == 0
            await service.run_once()
            assert len(calls) == 2 and set(calls) == {first.market_id, second.market_id}
            assert market.resolution_status["consecutiveFailures"] == 1
            await service.run_once()
            assert len(calls) == 4 and market.resolution_status["lastSuccessAt"]
            assert market.resolution_status["affectedMarketCount"] == 0
            assert not runtime.business["claims"] and runtime.validate()["ok"]
        finally:
            runtime.close()

    asyncio.run(run())


def test_known_claims_progress_while_gamma_is_throttled(tmp_path, clock):
    async def run():
        runtime, first, _ = two_holdings(tmp_path)

        def handle(request):
            return httpx.Response(429, headers={"Retry-After": "15"})

        market = MarketService(runtime, httpx.MockTransport(handle))
        service = RedemptionService(runtime, market)
        try:
            service.identify(first, {first.token_id: 1_000_000, "99": 0})
            claim = runtime.business["claims"][first.condition_id]
            await service.run_once()
            assert claim["state"] == "CONFIRMED"
            await service.run_once()
            assert clock.now == pytest.approx(115)
            assert claim["state"] == "CREDITED"
            assert market.resolution_status["affectedMarketCount"] == 1
            assert market.gamma.diagnostics()["rateLimited"] == 2
            assert runtime.validate()["ok"]
        finally:
            await market.close()
            runtime.close()

    asyncio.run(run())
