"""Archive receipts are independently timed account facts, not market results."""

import json
from datetime import UTC, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from pm_nautilus.backtest_archive import HOUR_MS, prepare, records, utc_ms
from test_backtest_engine import replay
from test_market import event


HOUR = utc_ms("2026-09-01T01:00:00Z")
FIRST, LAST = HOUR - 1_000, HOUR + 1_000
OBSERVED = HOUR - 500
A, B = "0x" + "a" * 64, "0x" + "b" * 64


def hour_files(path, hour, condition, books):
    rows = []
    for seq, (at, token_id) in enumerate(books):
        bid, ask = ("0.01", "0.02") if token_id % 2 else ("0.97", "0.98")
        rows.append(
            {
                "event_type": "book",
                "timestamp": datetime.fromtimestamp(at / 1000, UTC),
                "market": bytes.fromhex(condition[2:]),
                "asset_id": token_id.to_bytes(32),
                "row_ordinal": seq,
                "recv_lag_ms": 0,
                "mirror_dropped": False,
                "bids": [{"price": bid, "size": "50"}],
                "asks": [{"price": ask, "size": "50"}],
            }
        )
    order = [{"row_ordinal": i, "sequence": i} for i in range(len(rows))]
    files = {"lean": f"{hour}.parquet", "provenance": f"{hour}.ord.parquet"}
    pq.write_table(pa.Table.from_pylist(rows), path / files["lean"])
    pq.write_table(pa.Table.from_pylist(order), path / files["provenance"])
    return {"hour": hour, "files": [files]}


@pytest.fixture
def manifest(tmp_path):
    a, b = event(1), event(2)
    b["markets"][0].update(version="v2", conditionId=B, positionIds=["3", "4"])
    (tmp_path / "facts.json").write_text(json.dumps([a, b]))
    for name, data in [("a", a), ("b", b)]:
        final = data["markets"][0] | {
            "closed": True,
            "resolutionStatus": "resolved",
            "umaResolutionStatus": "resolved",
            "outcomePrices": ["1", "0"],
        }
        (tmp_path / f"{name}.json").write_text(json.dumps(final))
    return {
        "start": FIRST,
        "end": LAST,
        "conditions": [A, B],
        "metadata": [{"observedAt": FIRST, "events": ["facts.json"]}],
        "hours": [
            hour_files(tmp_path, HOUR - HOUR_MS, A, [(FIRST, 1), (FIRST, 2)]),
            hour_files(tmp_path, HOUR, B, [(HOUR, 3), (HOUR, 4), (HOUR + 1, 3)]),
        ],
        "settlements": [{"observedAt": OBSERVED, "market": "a.json"}],
    }


def test_archive_credit_crosses_hour_and_follows_all_same_ms_books(manifest, tmp_path):
    manifest["settlements"][0].update(creditedAt="2026-09-01T01:00:00Z", tokenId="1")
    source, target = tmp_path / "manifest.json", tmp_path / "events.ndjson"
    source.write_text(json.dumps(manifest))
    prepare(source, target)
    header, *rows = [json.loads(line) for line in target.read_text().splitlines()]
    assert [(row["type"], row["atMs"]) for row in rows] == [
        ("market", FIRST),
        ("book", FIRST),
        ("book", FIRST),
        ("settlement", OBSERVED),
        ("book", HOUR),
        ("book", HOUR),
        ("settlement_credit", HOUR),
        ("book", HOUR + 1),
    ]
    assert rows[-2] == {
        "type": "settlement_credit",
        "atMs": HOUR,
        "conditionId": A,
        "tokenId": "1",
        "protocolVersion": "v1",
    }
    result = replay(header, *rows)
    assert [(r["kind"], r["tokenId"], r["atMs"]) for r in result["fills"]] == [
        ("BUY", "1", FIRST),
        ("SETTLEMENT", "1", HOUR),
        ("BUY", "3", HOUR + 1),
    ]
    assert result["summary"]["endingCash"] == "49"


def test_receipts_follow_actual_time_even_when_confirmations_are_in_reverse(manifest, tmp_path):
    manifest["settlements"][0].update(creditedAt=LAST, tokenId="1")
    manifest["settlements"].append(
        {"observedAt": HOUR, "market": "b.json", "creditedAt": HOUR, "tokenId": "4"}
    )
    rows = list(records(manifest, tmp_path))
    assert [(r["type"], r["atMs"], r["protocolVersion"]) for r in rows if "conditionId" in r] == [
        ("settlement", OBSERVED, "v1"),
        ("settlement", HOUR, "v2"),
        ("settlement_credit", HOUR, "v2"),
        ("settlement_credit", LAST, "v1"),
    ]
    assert rows[-2]["tokenId"] == "4"  # Zero payout still has a credit timestamp.


@pytest.mark.parametrize("fields", [{}, {"creditedAt": LAST + 1, "tokenId": "1"}])
def test_missing_or_late_credit_never_generates_cash(manifest, tmp_path, fields):
    manifest["settlements"][0].update(fields)
    rows = list(records(manifest, tmp_path))
    types = [row["type"] for row in rows]
    assert "settlement" in types and "settlement_credit" not in types
    result = replay(*rows)
    assert result["summary"]["endingReceivable"] == "50"
    assert result["summary"]["endingCash"] == "0"
    assert result["summary"]["fillCount"] == 1


def test_credit_can_fall_inside_an_hour_without_quotes(manifest, tmp_path):
    manifest["hours"].pop()
    manifest["settlements"][0].update(creditedAt=HOUR + 5, tokenId="1")
    rows = list(records(manifest, tmp_path))
    assert rows[-2] == {"type": "gap", "atMs": HOUR}
    assert rows[-1]["type"] == "settlement_credit" and rows[-1]["atMs"] == HOUR + 5


@pytest.mark.parametrize(
    "fields,reason",
    [
        ({"creditedAt": OBSERVED}, "同时提供"),
        ({"tokenId": "1"}, "同时提供"),
        ({"creditedAt": OBSERVED - 1, "tokenId": "1"}, "早于"),
        ({"creditedAt": OBSERVED, "tokenId": 1}, "合约"),
        ({"creditedAt": OBSERVED, "tokenId": "3"}, "合约"),
        ({"creditedAt": LAST + 1, "tokenId": "3"}, "合约"),
    ],
)
def test_invalid_credit_identity_or_time(manifest, tmp_path, fields, reason):
    manifest["settlements"][0].update(fields)
    with pytest.raises(ValueError, match=reason):
        list(records(manifest, tmp_path))


def test_duplicate_credit_for_condition_rejected_even_for_other_leg(manifest, tmp_path):
    receipt = manifest["settlements"][0]
    receipt.update(creditedAt=OBSERVED, tokenId="1")
    manifest["settlements"].append(receipt | {"creditedAt": LAST, "tokenId": "2"})
    with pytest.raises(ValueError, match="重复"):
        list(records(manifest, tmp_path))
