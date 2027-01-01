"""Submillisecond order and message boundaries in synthetic archive shards."""

import json

import pytest

from test_backtest_archive import HOUR, event
from test_backtest_archive_integrity import metadata, quote, tape
from test_backtest_engine import replay


def stamp(ns):
    return f"2026-09-01T01:00:00.{ns:09d}Z"


@pytest.mark.parametrize(
    "observed,expected",
    [(10_099_999, 1), (10_100_000, 1), (10_900_000, 0), (11_000_000, 0)],
)
def test_tags_cannot_unlock_earlier_transient_quote(tmp_path, observed, expected):
    observations = [metadata(tmp_path), {"observedAt": stamp(observed), "officialTags": ["22"]}]
    rows = tape(
        tmp_path,
        quote(),
        quote(10.1, 42, price="0.02", frame=7),
        quote(10.2, 43, price="0.01", size="0", side="BUY", frame=8),
        manifest={"metadata": observations},
    )
    assert [row["atMs"] for row in rows[-3:]] == [HOUR + 11] * 3
    prefs = {"allCategories": False, "selectedCategoryIds": ["22"]}
    assert len(replay(*rows, preferences=prefs)["fills"]) == expected


def test_before_registration_snapshot_is_not_reused_even_one_nanosecond_earlier(tmp_path):
    observation = metadata(tmp_path) | {"observedAt": stamp(10_100_001)}
    rows = tape(
        tmp_path,
        quote(10.1, ask="0.02"),
        quote(10.2, 42),
        manifest={"metadata": [observation]},
    )
    assert [row["type"] for row in rows] == ["header", "market", "book", "book"]
    assert not replay(*rows)["fills"]


def test_distinct_tag_observations_in_one_millisecond_retain_receive_order(tmp_path):
    observations = [
        metadata(tmp_path),
        {"observedAt": stamp(10_100_001), "officialTags": []},
        {"observedAt": stamp(10_099_999), "officialTags": ["22"]},
    ]
    rows = tape(
        tmp_path,
        quote(),
        quote(10.1, 42, price="0.02", frame=7),
        manifest={"metadata": observations},
    )
    assert [row.get("officialTags") for row in rows[-3:]] == [["22"], None, []]
    assert rows[-2]["frameComplete"]


def test_later_confirmation_does_not_mask_received_trade(tmp_path):
    final = event()["markets"][0] | {
        "closed": True,
        "umaResolutionStatus": "resolved",
        "outcomePrices": ["1", "0"],
    }
    (tmp_path / "result.json").write_text(json.dumps(final))
    confirmation = {"observedAt": stamp(10_100_001), "market": "result.json"}
    rows = tape(
        tmp_path,
        quote(),
        quote(10.1, 42, price="0.02", frame=7),
        quote(10.2, 43, price="0.01", size="0", side="BUY", frame=8),
        manifest={"settlements": [confirmation]},
    )
    assert [row["type"] for row in rows[-2:]] == ["delta_batch", "settlement"]
    assert [fill["kind"] for fill in replay(*rows)["fills"]] == ["BUY"]


def test_later_gap_invalidates_same_millisecond_book(tmp_path):
    rows = tape(tmp_path, quote(10.1, ask="0.02"), manifest={"gaps": [stamp(10_100_001)]})
    assert [row["type"] for row in rows[-3:]] == ["book", "book", "gap"]
    assert not replay(*rows)["fills"]


def test_interleaved_frame_defers_evaluation_but_keeps_archive_order(tmp_path):
    rows = tape(
        tmp_path,
        quote(),
        quote(10, 42, price="0.02", frame=7),
        quote(10, 43, price="0.40", frame=8),
        quote(10, 44, price="0.01", size="0", side="BUY", frame=7),
        quote(11, 45, price="0.40", frame=9),
    )
    batches = [row for row in rows if row["type"] == "delta_batch"]
    assert [row["frameComplete"] for row in batches] == [False, False, False, True]
    assert [row["changes"][0]["levels"][0][0] for row in batches] == [
        20_000,
        400_000,
        10_000,
        400_000,
    ]
    assert not replay(*rows)["fills"]
