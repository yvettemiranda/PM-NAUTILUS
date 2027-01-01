"""Generated PF-sized fixtures, no network or exchange access."""

import json
from copy import deepcopy
from datetime import UTC, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from pm_nautilus.backtest_archive import HOUR_MS, records, utc_ms
from test_backtest_archive import A, HOUR, event
from test_backtest_engine import replay


def quote(
    ms=0,
    seq=41,
    *,
    epoch="e1",
    lag=0,
    price=None,
    size="50",
    side="SELL",
    frame=None,
    twin=0,
    kind=None,
    ask="0.30",
):
    row = {
        "event_type": kind or ("book" if price is None else "price_change"),
        "timestamp": datetime.fromtimestamp((HOUR + ms) / 1000, UTC),
        "market": bytes.fromhex(A[2:]),
        "asset_id": (1).to_bytes(32),
        "recv_lag_ms": lag,
        "mirror_dropped": twin is not None,
        "bids": [{"price": "0.01", "size": "50"}],
        "asks": [{"price": ask, "size": "50"}],
        "price": price,
        "size": size,
        "side": side,
    }
    provenance = {
        "venue_epoch": epoch,
        "venue_seq": seq,
        "source_witness": "p",
        "frame_id": frame,
        "twin_seq_delta": 1,
        "twin_recv_delta_ns": twin,
    }
    return row, provenance


def shard(root, *rows, offset=0):
    lean, order = [], []
    for i, (raw, aux) in enumerate(rows):
        lean.append(dict(raw, row_ordinal=i))
        order.append(dict(aux, row_ordinal=i, sequence=i * 2))
    paths = {"lean": f"{offset}.lean.parquet", "provenance": f"{offset}.order.parquet"}
    pq.write_table(pa.Table.from_pylist(lean), root / paths["lean"])
    pq.write_table(pa.Table.from_pylist(order), root / paths["provenance"])
    return {"hour": HOUR + offset, "files": [paths]}


def metadata(root, ms=0, **changes):
    a = event()
    a["markets"][0].update(changes)
    a["tags"] = [{"id": "22", "label": "Example"}]
    name = f"market-{ms}.json"
    (root / name).write_text(json.dumps(a))
    return {"observedAt": HOUR + ms, "events": [name]}


def tape(root, *rows, manifest=None):
    cfg = {"start": HOUR, "end": HOUR + 1000, "conditions": [A]}
    cfg.update(manifest or {})
    if "metadata" not in cfg:
        cfg["metadata"] = [metadata(root)]
    if rows:
        cfg["hours"] = [shard(root, *rows)]
    return list(records(cfg, root))


@pytest.mark.parametrize(
    "flags",
    [
        {"closed": True, "active": False, "acceptingOrders": False},
        {"acceptingOrders": False},
        {"enableOrderBook": False},
        {"tradingEligible": False},
    ],
)
def test_halt_closes_both_legs_and_reopen_requires_snapshots(tmp_path, flags):
    observations = [metadata(tmp_path), metadata(tmp_path, 10, **flags), metadata(tmp_path, 30)]
    rows = tape(
        tmp_path,
        quote(),
        quote(3, 42, lag=18, ask="0.02"),
        quote(40, 43, price="0.02"),
        quote(50, 43, ask="0.02"),
        manifest={"metadata": observations},
    )
    markets = [row for row in rows if row["type"] == "market"]
    assert [[t["open"] for t in row["tokens"]] for row in markets] == [
        [True, True],
        [False, False],
        [True, True],
    ]
    assert not any(row.get("atMs") == HOUR + 21 for row in rows)
    assert [fill["atMs"] for fill in replay(*rows)["fills"]] == [HOUR + 50]


def test_venue_resolution_before_registration_cannot_reopen(tmp_path):
    with pytest.raises(ValueError, match="没有任何已登记"):
        tape(
            tmp_path,
            quote(3, kind="market_resolved", twin=None),
            quote(4, lag=18, ask="0.02"),
            manifest={"metadata": [metadata(tmp_path, 5)]},
        )


def test_venue_resolution_hides_all_later_books_even_if_metadata_says_open(tmp_path):
    rows = tape(
        tmp_path,
        quote(),
        quote(3, kind="market_resolved", twin=None),
        quote(4, lag=18, ask="0.02"),
        manifest={"metadata": [metadata(tmp_path), metadata(tmp_path, 5)]},
    )
    assert not replay(*rows)["fills"]
    assert all(not t["open"] for t in rows[-1]["tokens"])


def test_tag_list_only_changes_when_observed(tmp_path):
    snapshots = [metadata(tmp_path), {"observedAt": HOUR + 200, "officialTags": ["22"]}]
    rows = tape(
        tmp_path, quote(22, ask="0.02"), manifest={"metadata": snapshots, "officialTags": ["22"]}
    )
    assert rows[1]["officialTags"] == [] and rows[-1]["tokens"] == []
    prefs = {"allCategories": False, "selectedCategoryIds": ["22"]}
    result = replay(*rows, preferences=prefs)
    assert [f["atMs"] for f in result["fills"]] == [HOUR + 200]


def test_cutoff_and_mirror_round_outward_and_signed_delta_crosses_hour(tmp_path):
    assert utc_ms("2026-09-01T01:00:00.000000001Z") == HOUR + 1
    assert utc_ms("2026-09-01T01:00:00.000999Z", floor=True) == HOUR
    hours = [
        shard(tmp_path, quote(-3, 41, lag=8, twin=1), offset=-HOUR_MS),
        shard(tmp_path, quote(15, 42, price="0.02", twin=-1_100_000)),
    ]
    rows = tape(tmp_path, manifest={"hours": hours})
    assert [(r["atMs"] - HOUR, r["tokenId"]) for r in rows[2:]] == [
        (5, "1"),
        (6, "2"),
        (14, "2"),
        (15, "1"),
    ]
    assert rows[3]["asks"] == [[990_000, 50_000_000]]
    assert rows[4]["levels"] == [[980_000, 50_000_000]] and rows[4]["side"] == "BUY"
    assert replay(*rows)["fills"][0]["atMs"] == HOUR + 15


def test_small_negative_lag_does_not_drop_cross_shard_row(tmp_path):
    hours = [
        shard(tmp_path, quote(-25, 41), offset=-HOUR_MS),
        shard(tmp_path, quote(4, 42, lag=-9, price="0.02")),
    ]
    rows = tape(
        tmp_path,
        manifest={"hours": hours, "start": HOUR - 25, "metadata": [metadata(tmp_path, -25)]},
    )
    assert rows[-1]["atMs"] == HOUR - 5
    assert rows[-1]["venueMs"] == HOUR + 4
    assert replay(*rows)["fills"][0]["atMs"] == HOUR - 5


def test_large_clock_inversion_rejected(tmp_path):
    with pytest.raises(ValueError, match="领先"):
        tape(tmp_path, quote(3600_000, lag=-3600_000))


def test_exchange_gap_blocks_both_mirrors_until_a_valid_baseline(tmp_path):
    rows = tape(
        tmp_path,
        quote(),
        quote(100, 43, price="0.02"),
        quote(120, 44, price="0.02"),
        quote(130, 43, ask="0.02"),
        quote(150, 44, ask="0.02"),
    )
    assert [r["tokenIds"] for r in rows if r["type"] == "gap"] == [["1"], ["2"]]
    assert not any(r.get("atMs") == HOUR + 130 for r in rows)
    result = replay(*rows)
    assert result["coverage"]["explicitGapCount"] == 2
    assert [r["atMs"] for r in result["fills"]] == [HOUR + 150]


def test_duplicate_and_stale_snapshot_ignored_on_healthy_book(tmp_path):
    rows = tape(
        tmp_path,
        quote(),
        quote(10, 42, price="0.40"),
        quote(20, 42, price="0.02"),
        quote(30, 41, ask="0.02"),
        quote(40, 43, price="0.02"),
    )
    assert not any(r.get("atMs") in (HOUR + 20, HOUR + 30) for r in rows)
    assert [r["atMs"] for r in replay(*rows)["fills"]] == [HOUR + 40]


def test_epoch_reset_waits_for_fresh_snapshot_and_rejects_old_publisher(tmp_path):
    rows = tape(
        tmp_path,
        quote(),
        quote(10, 1, epoch="e2", price="0.02"),
        quote(20, 2, epoch="e2"),
        quote(22, 42, ask="0.02"),
        quote(30, 3, epoch="e2", price="0.02"),
    )
    assert sum(r["type"] == "gap" for r in rows) == 2
    assert not any(r.get("atMs") == HOUR + 22 for r in rows)
    assert [r["atMs"] for r in replay(*rows)["fills"]] == [HOUR + 30]


def test_numbered_changes_survive_clock_reversal(tmp_path):
    rows = tape(tmp_path, quote(50), quote(49, 42, lag=10, price="0.02"))
    assert rows[-1]["venueMs"] == HOUR + 50
    assert replay(*rows)["fills"][0]["atMs"] == HOUR + 59


def test_new_numbered_baseline_cannot_predate_pre_snapshot_delta(tmp_path):
    rows = tape(
        tmp_path, quote(1, 42, price="0.02"), quote(10, 41, ask="0.02"), quote(20, 42, ask="0.02")
    )
    assert not any(r.get("atMs") == HOUR + 10 for r in rows)
    assert [f["atMs"] for f in replay(*rows)["fills"]] == [HOUR + 20]


@pytest.mark.parametrize("ids,expected", [((None, None), 0), ((7, 7), 0), ((7, 8), 1)])
def test_frame_boundaries_are_not_inferred_from_timestamps(tmp_path, ids, expected):
    rows = tape(
        tmp_path,
        quote(),
        quote(10, 42, price="0.02", frame=ids[0]),
        quote(10, 43, price="0.01", size="0", side="BUY", frame=ids[1]),
    )
    assert rows[0]["evaluationPolicy"] == "end_of_millisecond"
    assert sum(r["type"] == "delta_batch" for r in rows) == len(set(ids) - {None})
    result = replay(*rows)
    assert len(result["fills"]) == expected
    if ids[0] is None:
        assert len([r for r in rows if r["type"] == "delta"]) == 4
        legacy = deepcopy(rows)
        del legacy[0]["evaluationPolicy"]
        assert len(replay(*legacy)["fills"]) == 1


def test_gap_in_named_frame_makes_prefix_unusable(tmp_path):
    rows = tape(
        tmp_path,
        quote(),
        quote(10, 42, price="0.02", frame=7),
        quote(10, 44, price="0.01", size="0", side="BUY", frame=7),
    )
    assert not any(r["type"] == "delta_batch" for r in rows)
    assert not replay(*rows)["fills"]


@pytest.mark.parametrize("key", ["createdAt", "updatedAt"])
def test_earlier_observation_cannot_use_later_market_data(tmp_path, key):
    obs = metadata(tmp_path, **{key: "2026-09-01T01:00:00.001Z"})
    with pytest.raises(ValueError, match=key):
        tape(tmp_path, quote(), manifest={"metadata": [obs]})


def test_submillisecond_credit_cannot_precede_confirmation(tmp_path):
    raw = event()["markets"][0] | {
        "closed": True,
        "umaResolutionStatus": "resolved",
        "outcomePrices": ["1", "0"],
    }
    (tmp_path / "final.json").write_text(json.dumps(raw))
    receipt = {
        "observedAt": "2026-09-01T01:00:00.002000002Z",
        "creditedAt": "2026-09-01T01:00:00.002000001Z",
        "tokenId": "1",
        "market": "final.json",
    }
    with pytest.raises(ValueError, match="到账时间不能早于"):
        tape(tmp_path, quote(), manifest={"settlements": [receipt]})
    receipt["creditedAt"] = "2026-09-01T01:00:00.003000001Z"
    rows = tape(tmp_path, quote(), manifest={"settlements": [receipt]})
    assert [r["atMs"] for r in rows[-2:]] == [HOUR + 3, HOUR + 4]
