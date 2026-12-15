"""Replay the effective venue time of accepted Nex deltas, per outcome."""

import asyncio

import msgspec
import pytest

from pm_nautilus.backtest_engine import MAX_TIME_MS, run_backtest
from pm_nautilus.capture import CAPTURE_SCOPE
from pm_nautilus.market import MarketService
from test_backtest_engine import NS_PER_MS, START, book, header, market, replay, tokens
from test_capture_feed import Tape, change, frame
from test_capture_replay import PREFS, control, filtered, scope
from test_runtime import setup


def test_skewed_sequenced_fill_replays_without_advancing_sibling(tmp_path, monkeypatch):
    async def run():
        runtime, clock, _ = setup(tmp_path)
        runtime.add_tokens(tokens())
        runtime.update_preferences(PREFS, capital="1")
        clock.set_time(START * NS_PER_MS)
        monkeypatch.setattr("pm_nautilus.capture_feed.time_ns", clock.timestamp_ns)
        tape = Tape()
        service = MarketService(runtime, capture=tape)
        try:
            runtime.book("1", [(15_000, 50_000_000)], [(20_000, 50_000_000)])
            runtime.book(
                "2", [(1_000, 50_000_000)], [(40_000, 50_000_000)], (START - 10) * NS_PER_MS
            )
            runtime.start()
            clock.set_time((START + 1000) * NS_PER_MS)
            service.message(
                frame(
                    change("1", "BUY", "0.45", "50") | {"epoch": "a", "seq": 1},
                    change("2", "BUY", "0.002", "40") | {"epoch": "a", "seq": 1},
                    at=START - 1,
                ),
                {"1", "2"},
            )
            assert runtime.cash() == 22_500_000
            batch = next(row for row in tape.rows if row["type"] == "delta_batch")
            assert batch["venueMs"] == START - 1
            first, second = batch["changes"]
            assert first["venueMs"] == START
            assert "venueMs" not in second

            def replay_tape():
                rows = [header() | {"captureScope": CAPTURE_SCOPE}, *tape.rows]
                return run_backtest(
                    map(msgspec.json.encode, rows), preferences=PREFS, starting_cash="1"
                )

            result = replay_tape()
            assert result["summary"]["endingCash"] == "22.5"
            assert result["coverage"]["ignoredDeltaCount"] == 0
            assert [r["side"] for r in result["fills"]] == ["BUY", "SELL"]
            del first["venueMs"]
            assert replay_tape()["coverage"]["ignoredDeltaCount"] == 1
        finally:
            await service.close()
            runtime.close()

    asyncio.run(run())


def batch(override):
    update = {"tokenId": "1", "side": "BUY", "levels": [[450_000, 50_000_000]], "venueMs": override}
    return {"type": "delta_batch", "atMs": START + 1, "venueMs": START - 1, "changes": [update]}


@pytest.mark.parametrize("value", [None, True, "123", -1, START - 2, MAX_TIME_MS + 1])
def test_capture_rejects_invalid_or_regressing_delta_time(value):
    with pytest.raises(ValueError, match="盘口时间"):
        replay(
            header() | {"captureScope": CAPTURE_SCOPE},
            scope(),
            *filtered(),
            control(),
            batch(value),
            preferences=PREFS,
        )


def test_regular_backtest_keeps_batch_time_only():
    result = replay(header(), market(), book("1"), book("2", ask=980_000), batch(START))
    assert result["coverage"]["ignoredDeltaCount"] == 1
