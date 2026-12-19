"""TEST keyset projection must leave all market decisions and failures intact."""

import asyncio
import json
from copy import deepcopy
from itertools import product
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from nautilus_trader.common.component import TestClock

from pm_nautilus.market import EVENTS_KEYSET, MarketService, _EVENTS_JSON, normalize
from pm_nautilus.test_discovery import scan_page
from pm_nautilus.test_market import TestMarketHub, create_market_service
from pm_nautilus.test_runtime import TestRuntime
from test_market import category_response, event, market_option


def full_page():
    v1 = event(1)
    v1.update(
        title="Title 🌎",
        slug="event-title",
        tags=[{"id": 1, "label": "Tag"}],
        startTime="2026-09-05T00:00:00Z",
        version="v1",
    )
    v1["markets"][0].update(
        feesEnabled=True,
        feeSchedule={"rate": 0.025, "exponent": 2},
        negRisk=False,
        tradingEligible=True,
        tags=[{"id": "abc", "slug": "slug"}],
        question="Question?",
        gameStartTime="2026-09-03T00:00:00Z",
        startDate="2026-09-02T00:00:00Z",
        endDate="2026-09-07T00:00:00Z",
    )
    v2 = event(2)
    v2["markets"] = [
        market_option(2, version="v2", resolutionStatus="active", positionIds=["500", "501"]),
        market_option(3, version="v2", resolutionStatus="resolved", positionIds=["502", "503"]),
        market_option(4, tradingEligible=False),
    ]
    augmented = event(3)
    augmented.update(negRiskAugmented=True, negRisk=True, enableNegRisk=True)
    augmented["markets"] = [
        market_option(5, title="First"),
        market_option(6, groupItemTitle="Candidate", negRiskOther=True),
        market_option(7, groupItemTitle="Second"),
        market_option(8, groupItemTitle="Other", title="Title"),
        market_option(9, question="Fallback title"),
    ]
    for row in (v1, v2, augmented):
        row["unused"] = {"description": "ignored" * 500}
        for market in row["markets"]:
            market["unused"] = ["ignored"] * 30
    return {"events": [v1, v2, augmented], "next_cursor": "opaque-🌎", "unused": 1}


def observation(page, flags):
    independent, augmented, v2 = flags
    counts = {}
    tokens = []
    checked = set()
    for row in page["events"]:
        tokens.extend(
            normalize(
                row,
                include_independent=independent,
                include_augmented=augmented,
                include_v2=v2,
                counters=counts,
            )
        )
        checked.update(
            str(m["id"])
            for m in row.get("markets") or []
            if isinstance(m, dict) and m.get("id") is not None
        )
    return tokens, counts, checked, [e["id"] for e in page["events"]], page.get("next_cursor")


def test_preserve_normalization_for_all_scopes_and_absent_null_or_false_values():
    page = full_page()
    fallback = Mock(wraps=_EVENTS_JSON.decode)
    fields = [
        (i, -1, key)
        for i, row in enumerate(page["events"])
        for key in row
        if key not in ("unused", "id", "markets")
    ]
    fields.extend(
        (i, j, key)
        for i, row in enumerate(page["events"])
        for j, m in enumerate(row["markets"])
        for key in m
        if key != "unused"
    )
    for i, j, key in [(-1, -1, None), *fields]:
        sample = deepcopy(page)
        if key:
            item = sample["events"][i]
            if j >= 0:
                item = item["markets"][j]
            del item[key]
        # Type distinctions and nested tag / schedule values stay intact.
        sample["events"].extend(
            [
                event(20) | {"active": 1},
                event(21) | {"closed": None},
                event(22) | {"markets": [market_option(22, tradingEligible=0)]},
                event(23) | {"markets": [market_option(23, version="v2", positionIds="[]")]},
            ]
        )
        raw = json.dumps(sample, ensure_ascii=False).encode()
        full = _EVENTS_JSON.decode(raw)
        projected = scan_page(raw, fallback)
        assert "unused" not in projected
        for row in projected["events"]:
            assert "unused" not in row
            assert all("unused" not in m for m in row["markets"])
        for flags in product([False, True], repeat=3):
            assert observation(projected, flags) == observation(full, flags), (i, j, key, flags)
    fallback.assert_not_called()


@pytest.mark.parametrize(
    "raw",
    [
        b'{"events":[null]}',
        b'{"events":[{"markets":[1]}]}',
        b'{"events":[],"junk":"\xff"}',
        b'{"events":[],"junk":"\\ud800"}',
        b'{"events":[],"junk":' + b"1" * 5000 + b"}",
        b'{"events":[',
        json.dumps(full_page()).encode("utf-16"),
    ],
)
def test_anomalies_return_to_original_parser_even_in_ignored_fields(raw):
    fallback = Mock(return_value=object())
    assert scan_page(raw, fallback) is fallback.return_value
    fallback.assert_called_once_with(raw)


def test_only_original_pure_test_scan_projects_and_wrapped_get_preserves_all_fields(
    tmp_path, monkeypatch
):
    async def run():
        page = full_page()
        page.pop("next_cursor")
        blocking = asyncio.Event()
        release = asyncio.Event()

        async def handler(request):
            if (reply := category_response(request)) is not None:
                return reply
            if "limit" in request.url.params:
                blocking.set()
                await release.wait()
            return httpx.Response(200, json=page)

        runtime = TestRuntime(tmp_path / "ledger.sqlite", clock=TestClock())
        hub = TestMarketHub(transport=httpx.MockTransport(handler))
        service = create_market_service(runtime, hub=hub)
        hub.sync_subscriptions = AsyncMock()
        probe = Mock(wraps=scan_page)
        monkeypatch.setattr("pm_nautilus.test_market.scan_page", probe)
        try:
            task = asyncio.create_task(MarketService.scan(hub))
            await asyncio.wait_for(blocking.wait(), 2)
            assert await hub.get(EVENTS_KEYSET) == page
            assert await hub.discovery_page() == page
            release.set()
            await task
            probe.assert_called_once()
            assert hub.scan_status["lastError"] is None
            assert hub.discovery_status["checkedMarketCount"] == 9
            assert await hub.get(EVENTS_KEYSET) == page
            other = Mock(
                spec=MarketService, closed=False, storage_available=True, unsupported_ticks={}
            )
            other.market_scope.return_value = (False, False)
            hub.services.add(other)
            try:
                await MarketService.scan(hub)
            finally:
                hub.services.remove(other)
            probe.assert_called_once()
            original = hub.get

            async def wrapped(url, **params):
                data = await original(url, **params)
                if url == EVENTS_KEYSET:
                    assert data == page
                return data

            monkeypatch.setattr(hub, "get", wrapped)
            await MarketService.scan(hub)
            probe.assert_called_once()
            assert hub._scan_page_owner is None
        finally:
            release.set()
            await service.close()
            await hub.close()
            runtime.close()

    asyncio.run(run())
