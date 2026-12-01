"""Local health recovery and history-scaled views; no private clients or signing."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pm_nautilus.books import Book
from pm_nautilus.config import Preferences
from pm_nautilus.live import LiveExecution, _LedgerGate
from pm_nautilus.rules import Fees, Token
from pm_nautilus.store import Store
from pm_nautilus.strategy import Runtime
from pm_nautilus.views import dashboard

DAY = 86_400_000_000_000


@pytest.mark.parametrize("manual_pause", [False, True])
@pytest.mark.parametrize("valid", [True, False])
def test_live_health_recovers_only_after_complete_validation(monkeypatch, valid, manual_pause):
    values = {}
    owner = SimpleNamespace(
        status="RUNNING",
        store=SimpleNamespace(_closed=False, put=lambda key, value: values.update({key: value})),
        validate_async=AsyncMock(
            return_value={"ok": valid, "errors": [] if valid else ["mismatch"]}
        ),
        drain=Mock(),
    )

    def pause():
        owner.status = "PAUSED"

    owner.pause = Mock(side_effect=pause)
    client = SimpleNamespace(
        owner=owner,
        ready=True,
        open_orders_clear=True,
        sync_owned=AsyncMock(side_effect=[ConnectionError("temporary outage"), None]),
        generate_position_status_reports=AsyncMock(),
        _reconcile_requested=asyncio.Event(),
        _ledger_gate=_LedgerGate(),
        _ledger_validation=None,
    )
    client._validate_ledger = LiveExecution._validate_ledger.__get__(client)
    client._invalidate_ledger = LiveExecution._invalidate_ledger.__get__(client)

    async def check_open_orders():
        client.open_orders_clear = True
        client._reconcile_requested.set()

    client._check_open_orders = AsyncMock(side_effect=check_open_orders)
    rounds = []

    async def finish_round(_delay):
        rounds.append((client.ready, owner.status, values.get("live_error")))
        if len(rounds) == 1:
            # A transport failure must not claim that custody or the journal was checked.
            if manual_pause:
                owner.pause()
            owner.validate_async.assert_not_awaited()
            client.generate_position_status_reports.assert_not_awaited()
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr("pm_nautilus.live.asyncio.sleep", finish_round)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(LiveExecution.maintain(client))

    assert rounds[0] == (False, "RUNNING", "账户只读核对暂时不可用，等待重新核对")
    assert rounds[1] == (
        valid,
        "RUNNING" if valid and not manual_pause else "PAUSED",
        None if valid else "ValueError",
    )
    assert client.sync_owned.await_count == 2
    client.generate_position_status_reports.assert_awaited_once_with(None)
    owner.validate_async.assert_awaited_once_with()
    assert owner.drain.call_count == int(valid)


def test_dashboard_filters_history_and_batches_active_event_locks(tmp_path, monkeypatch):
    """Closed history must not be decoded once per Event on each 500ms refresh."""
    store = Store(tmp_path / "history.sqlite")
    try:
        r = SimpleNamespace(
            store=store,
            mode="TEST",
            business=store.get("business"),
            preferences=Preferences(),
            tokens={},
            books={},
            events={},
            evaluations={},
            now=DAY,
            status="PAUSED",
            monitored=set(),
            cash=lambda: 100_000_000,
        )
        r.active_intents = lambda eid: Runtime.active_intents(r, eid)
        r.held_cash = lambda: Runtime.held_cash(r)
        for number in range(200):
            tid, eid = str(number), f"event-{number}"
            r.tokens[tid] = Token(
                tid,
                eid,
                f"market-{number}",
                f"condition-{number}",
                "YES",
                2,
                False,
                0,
                10 * DAY,
                Fees(False, 0),
                5_000_000,
                1_000,
            )
            r.books[tid] = Book()
            r.events[eid] = {tid}
            r.monitored.add(tid)

        def intent(eid, terminal):
            return {
                "event_id": eid,
                "token_id": "0",
                "side": "BUY",
                "cash": 1_000_000,
                "spent": 400_000,
                "terminal": terminal,
            }

        with store.transaction():
            for number in range(2_000):
                store.save_intent(f"old-{number}", intent(f"event-{number % 200}", True))
            store.save_intent("pending", intent("event-0", False))

        original = store.intents
        filtered_calls = []

        def active_only(*args, **kwargs):
            assert kwargs.get("active_only") is True, "Dashboard loaded unfiltered history"
            filtered_calls.append(kwargs.get("event_id"))
            result = original(*args, **kwargs)
            assert all(not i["terminal"] for i in result.values())
            return result

        monkeypatch.setattr(store, "intents", active_only)
        queries = []
        store.db.set_trace_callback(queries.append)
        result = dashboard(r, limit=200)
        store.db.set_trace_callback(None)

        # Reservation and lock projections each load the active set once.
        assert filtered_calls == [None, None]
        locked = [event["eventId"] for event in result["marketScan"]["events"] if event["locked"]]
        assert locked == ["event-0"]
        assert result["portfolio"]["reservedCash"] == "0.6"
        assert result["portfolio"]["availableCash"] == "99.4"
        event_queries = [
            query for query in queries if "FROM intents" in query and "event_id=" in query
        ]
        assert not event_queries
        batch_queries = [
            query for query in queries if "SELECT order_id,payload FROM intents" in query
        ]
        assert len(batch_queries) == 2
        for query in set(batch_queries):
            assert "WHERE" in query.upper()
            assert "json_extract(payload,'$.terminal')=0" in query
            plan = store.db.execute("EXPLAIN QUERY PLAN " + query).fetchall()
            assert any("USING INDEX intents_open" in row[3] for row in plan), plan
    finally:
        store.close()


def test_pending_unknown_post_blocks_clean_maintenance_until_its_terminal_evidence(monkeypatch):
    intent = {"terminal": False, "submit_unknown": True}
    store = SimpleNamespace(intent=lambda oid: intent, put=Mock())
    owner = SimpleNamespace(store=store, status="PAUSED", pause=Mock(), drain=Mock())
    client = SimpleNamespace(
        owner=owner,
        ready=False,
        open_orders_clear=True,
        _reconcile_requested=asyncio.Event(),
        _ledger_ok=True,
        _unknown_submits={"unconfirmed-fak"},
        sync_owned=AsyncMock(),
        generate_position_status_reports=AsyncMock(),
        _validate_ledger=AsyncMock(return_value={"ok": True}),
        _check_open_orders=AsyncMock(),
    )
    seen = []

    async def next_round(_wait, timeout):
        _wait.close()
        seen.append((client.ready, owner.status))
        if len(seen) == 1:
            intent["terminal"] = True
            raise TimeoutError
        raise asyncio.CancelledError

    monkeypatch.setattr("pm_nautilus.live.asyncio.wait_for", next_round)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(LiveExecution.maintain(client))
    assert seen == [(False, "PAUSED"), (True, "PAUSED")]
    owner.drain.assert_called_once()
    assert not client._unknown_submits


def test_running_outage_defers_quotes_before_intents_and_recovers_by_fresh_arbitration(tmp_path):
    from test_live_recovery import controlled_runtime, flush, fund, token
    from pm_nautilus.live import _hold_read_gate

    async def run():
        async with controlled_runtime(tmp_path / "outage.sqlite") as runtime:
            await fund(runtime)
            t = token(runtime)
            runtime.add_tokens([t])
            client = runtime.client
            client.ready = client.open_orders_clear = True
            runtime.start()
            _hold_read_gate(client)
            for n in range(12):
                runtime.book(t.token_id, [(90_000, 100_000_000)], [(100_000, 10_000_000 + n)])
                assert runtime.submit(t, "SELL", 5_000_000, 100_000) is None
            assert runtime.status == "RUNNING"
            assert not runtime.store.intents() and not runtime.store.events()
            assert client._deferred_events == {t.event_id}
            # With the feed now quiet, only reconciliation dirties the Event.
            client.sync_owned = AsyncMock()
            client.generate_position_status_reports = AsyncMock()
            client._http_client.get_open_orders = Mock(return_value=[])
            task = asyncio.create_task(client.maintain())
            try:
                async with asyncio.timeout(3):
                    while not runtime.store.intents():
                        await asyncio.sleep(0)
                await flush()
                (intent,) = runtime.store.intents().values()
                assert intent["kind"] == "BUY" and intent["execution_limit"] == 100_000
                assert client.ready and not client._deferred_events
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
