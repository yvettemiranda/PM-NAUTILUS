"""Use an independent TEST ledger to distinguish resolution from spendable cash."""

import asyncio
from dataclasses import asdict, replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_backtest_engine import (
    NS_PER_MS,
    START,
    ReplayClock,
    book,
    credit,
    header,
    market,
    replay,
    settlement,
    tokens,
)

from pm_nautilus.backtest_compare import export_observed
from pm_nautilus.market import MarketService
from pm_nautilus.redemption import RedemptionService
from pm_nautilus.test_runtime import create_runtime
from pm_nautilus.views import portfolio_view

PREFS = {"maxBuyPriceCents": "5"}
END = START + 7_000


def markets():
    return tokens() + [
        replace(
            t,
            token_id=str(int(t.token_id) + k),
            event_id=f"event-{k}",
            market_id=f"market-{k}",
            condition_id=f"c{k}",
        )
        for k in (2, 4)
        for t in tokens()
    ]


def offer(tid, elapsed=0, *, cheap=True):
    bid, ask = (15_000, 20_000) if cheap else (940_000, 950_000)
    return book(tid, START + elapsed, bid=bid, ask=ask) | {"bids": [[bid, 50_000_000]]}


def simulate(*events, preferences=PREFS, end_ms=END):
    return replay(
        header(end=END),
        market() | {"tokens": [asdict(t) for t in markets()]},
        *(offer(str(i), cheap=i in (1, 3)) for i in range(1, 7)),
        settlement(1_000),
        *events,
        preferences=preferences,
        starting_cash="2",
        end_ms=end_ms,
    )


async def reference(path, slow):
    """Hold an unrelated lookup open past the next redemption pass in the slow run."""
    clock = ReplayClock()
    clock.set_time(START * NS_PER_MS)
    runtime = create_runtime(path, clock=clock)
    service = MarketService(runtime)
    gate, confirmed = asyncio.Event(), asyncio.Event()
    task = None
    try:
        runtime.update_preferences(PREFS, capital="2")
        runtime.add_tokens(markets())
        for i in range(1, 7):
            bid, ask = (15_000, 20_000) if i in (1, 3) else (940_000, 950_000)
            runtime.book(str(i), [(bid, 50_000_000)], [(ask, 50_000_000)])
        runtime.start()
        assert runtime.cash() == 0
        clock.set_time((START + 1_000) * NS_PER_MS)

        async def get(url):
            if url.endswith("/market"):
                return dict(
                    id="market",
                    conditionId="condition",
                    closed=True,
                    umaResolutionStatus="resolved",
                    clobTokenIds=["1", "2"],
                    outcomes=["Yes", "No"],
                    outcomePrices=["1", "0"],
                )
            if slow:
                await gate.wait()
            return dict(id="market-2", conditionId="c2", closed=False)

        redemption = RedemptionService(runtime, SimpleNamespace(get=get))
        advance = redemption.advance

        async def observed(item):
            await advance(item)
            confirmed.set()

        redemption.advance = observed
        task = asyncio.create_task(redemption.run_once())
        await asyncio.wait_for(confirmed.wait(), 5)
        if not slow:
            await task
        clock.set_time((START + 5_000) * NS_PER_MS)
        runtime.refresh_eligibility()
        runtime.drain()
        if task.done():
            await redemption.run_once()
        assert runtime.cash() == (0 if slow else 50_000_000)
        clock.set_time((START + 6_000) * NS_PER_MS)
        runtime.book("5", [(15_000, 50_000_000)], [(20_000, 50_000_000)])
        gate.set()
        await task
        clock.set_time(END * NS_PER_MS)
        return portfolio_view(runtime)
    finally:
        gate.set()
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)
        await service.close()
        runtime.close()


def fill_facts(row):
    return (
        row["atMs"],
        row["tokenId"],
        row["side"],
        row["kind"],
        *(Decimal(row[key]) for key in ("price", "quantity", "fee", "amount", "limit")),
    )


@pytest.mark.parametrize("slow", [False, True], ids=["no-delay", "query-delayed"])
def test_replay_does_not_spend_before_credit(tmp_path, slow):
    path = tmp_path / "test.sqlite"
    positions, portfolio = asyncio.run(reference(path, slow))
    observed = export_observed(path, START, END)["fills"]
    credits = [
        credit(f["atMs"] - START) | {"tokenId": f["tokenId"]}
        for f in observed
        if f["kind"] == "SETTLEMENT"
    ]
    assert credits == ([] if slow else [credit(5_000)])
    result = simulate(*credits, offer("5", 6_000))
    assert list(map(fill_facts, result["fills"])) == list(map(fill_facts, observed))
    summary = result["summary"]
    assert {p["tokenId"]: p["quantity"] for p in positions} == (
        {"3": "50"} if slow else {"3": "50", "5": "50"}
    )
    assert summary["openPositionCount"] == len(positions)
    assert summary["pendingSettlementCount"] == int(slow)
    assert summary["endingReceivable"] == portfolio["pendingRedemption"] == ("50" if slow else "0")
    assert summary["endingCash"] == portfolio["availableCash"] == ("0" if slow else "49")
    assert summary["realizedPnl"] == portfolio["realizedPnl"] == ("0" if slow else "49")
    assert summary["endingEquity"] == portfolio["totalFunds"] == ("50.75" if slow else "50.5")
    assert summary["endingPnl"] == portfolio["knownTotalPnl"]
    assert result["coverage"]["status"] == ("partial" if slow else "scoped")


def test_late_credit_does_not_leak_across_end_or_trigger_retroactive_buy():
    events = (offer("5", 6_000), credit(6_001))
    before = simulate(*events, end_ms=START + 6_000)
    after = simulate(*events)
    assert [f["tokenId"] for f in before["fills"]] == ["1", "3"]
    assert after["fills"][:-1] == before["fills"]
    assert after["fills"][-1]["kind"] == "SETTLEMENT"
    assert after["fills"][-1]["atMs"] == START + 6_001
    assert before["summary"]["endingCash"] == after["summary"]["endingReceivable"] == "0"
    assert after["summary"]["endingCash"] == before["summary"]["endingReceivable"] == "50"
    assert before["summary"]["endingEquity"] == after["summary"]["endingEquity"] == "50.75"


def test_equal_time_credit_preserves_input_order():
    receipt, opportunity = credit(6_000), offer("5", 6_000)
    first, last = simulate(receipt, opportunity), simulate(opportunity, receipt)
    assert [(f["kind"], f["tokenId"]) for f in first["fills"][2:]] == [
        ("SETTLEMENT", "1"),
        ("BUY", "5"),
    ]
    assert last["fills"] == first["fills"][:-1]
    assert last["summary"]["endingCash"] == "50"


def test_credit_cannot_fund_an_account_without_the_matching_rights():
    unheld = simulate(credit(5_000), offer("5", 6_000), preferences={"maxBuyPriceCents": "1.9"})
    assert unheld["fills"] == []
    assert unheld["summary"]["endingCash"] == unheld["summary"]["endingEquity"] == "2"
    assert unheld["summary"]["pendingSettlementCount"] == 0
    wrong_outcome = simulate(credit(5_000) | {"tokenId": "2"}, offer("5", 6_000))
    assert [f["tokenId"] for f in wrong_outcome["fills"]] == ["1", "3"]
    assert wrong_outcome["summary"]["endingCash"] == "0"
    assert wrong_outcome["summary"]["endingReceivable"] == "50"
    assert wrong_outcome["coverage"]["unmatchedCreditCount"] == 1


def test_scheduled_strategy_pass_precedes_credit_at_control_boundary():
    opportunity = offer("5", 4_998)
    early = simulate(opportunity, credit(4_999))
    boundary = simulate(opportunity, credit(5_000))
    assert [(f["atMs"] - START, f["kind"]) for f in early["fills"][2:]] == [
        (4_999, "SETTLEMENT"),
        (5_000, "BUY"),
    ]
    assert [(f["atMs"] - START, f["kind"]) for f in boundary["fills"][2:]] == [
        (5_000, "SETTLEMENT")
    ]


@pytest.mark.parametrize("budget,quantity,cash", [("1", "25", "26"), ("2", "50", "50")])
def test_identical_credit_time_uses_each_accounts_own_quantity(budget, quantity, cash):
    result = replay(
        header(end=END),
        market(),
        book("1", bid=35_000, ask=40_000),
        book("2", bid=940_000, ask=950_000),
        settlement(1_000),
        credit(5_000),
        preferences=PREFS | {"orderAmount": budget},
        starting_cash="2",
    )
    buy, paid = result["fills"]
    assert paid["kind"] == "SETTLEMENT"
    assert buy["quantity"] == paid["quantity"] == paid["amount"] == quantity
    assert result["summary"]["endingCash"] == result["summary"]["endingEquity"] == cash
