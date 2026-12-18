"""The initial scan may share immutable values, never a stale listing or a book."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
from nautilus_trader.common.component import TestClock

from pm_nautilus.market import normalize
from pm_nautilus.test_market import TestMarketHub, create_market_service
from pm_nautilus.test_metadata import reuse_public_token
from pm_nautilus.test_runtime import TestRuntime
from test_market import category_response, event, market_option


def test_first_scan_after_restart_reuses_only_exact_public_rows(tmp_path):
    async def run():
        path = tmp_path / "test.sqlite"
        data = event()
        data["tags"] = [{"id": "2", "label": "Long shared category name"}]
        fresh = normalize(data)
        old = event(5)
        old["markets"] = [market_option(5)]
        original = TestRuntime(path, clock=TestClock())
        try:
            original.add_tokens([fresh[0], replace(fresh[1], question="changed"), *normalize(old)])
        finally:
            original.close()
        runtime = TestRuntime(path, clock=TestClock())
        saved = dict(runtime.tokens)

        def handler(request):
            answer = category_response(request)
            return answer if answer is not None else httpx.Response(200, json={"events": [data]})

        hub = TestMarketHub(httpx.MockTransport(handler))
        service = create_market_service(runtime, hub=hub)
        hub.sync_subscriptions = AsyncMock()
        try:
            assert saved["1"].category_labels[0] is saved["2"].category_labels[0]
            await service.scan()
            assert hub.runtime.tokens == {t.token_id: t for t in fresh}
            assert hub.runtime.tokens["1"] is saved["1"]
            assert hub.runtime.tokens["2"] is not saved["2"]
            assert runtime.tokens["2"] == fresh[1]
            assert not runtime.tokens["10"].open and not runtime.tokens["11"].open
            assert runtime.store.intents() == {}
            assert not hub.runtime.books and not runtime.books
        finally:
            await service.close()
            await hub.close()
            runtime.close()

    asyncio.run(run())


def test_public_reuse_rejects_mutable_or_differently_typed_fields():
    token = normalize(event())[0]
    for other in (
        replace(token, neg_risk=0),
        replace(token, tick=float(token.tick)),
        replace(token, fees=replace(token.fees, rate=0.0)),
    ):
        assert other == token
        assert reuse_public_token(other, token) is token
    first = replace(token, question=["old"])
    second = replace(token, question=["old"])
    assert reuse_public_token(first, second) is second
