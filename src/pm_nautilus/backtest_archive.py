"""Convert scoped Pendulum Flow v3.1 L2 files and dated market facts to replay NDJSON."""

import argparse
import json
import os
import re
import tempfile
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import UTC, datetime
from heapq import heappop, heappush
from itertools import groupby
from pathlib import Path

from . import backtest_engine
from .books import Book
from .config import SCALE, micros
from .market import normalize, resolution
from .market_feed import MarketFeed

KINDS = {"book", "price_change", "tick_size_change", "market_resolved"}
BOOK_COLUMNS = [
    "event_type",
    "timestamp",
    "market",
    "asset_id",
    "row_ordinal",
    "recv_lag_ms",
    "mirror_dropped",
    "bids",
    "asks",
    "price",
    "size",
    "side",
    "new_tick_size",
    "winning_asset_id",
    "winning_outcome",
    "frame_id",
    "message_id",
]
PROVENANCE_COLUMNS = [
    "row_ordinal",
    "sequence",
    "twin_seq_delta",
    "twin_recv_delta_ns",
    # Optional on older PF captures. Collector sequence is not an exchange cursor.
    "venue_seq",
    "venue_epoch",
    "source_witness",
    "frame_id",
    "message_id",
]
HOUR_MS = 3_600_000
NS_PER_MS = 1_000_000
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _time_ns(value):
    if value.tzinfo is None:
        raise ValueError("时间须带时区")
    delta = value - EPOCH
    return ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000


def _ceil_ms(ns):
    return -(-ns // NS_PER_MS)


def _utc_ns(value):
    if type(value) is int and 0 < value <= 4_102_444_800_000:
        return value * NS_PER_MS
    if not isinstance(value, str):
        raise ValueError("时间须为 ISO 8601（带时区）或毫秒时间戳")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    # fromisoformat truncates fractional digits beyond microseconds. A late
    # observation or receipt must never become available one millisecond early.
    fraction = re.search(r"[T ]\d\d:?\d\d:?\d\d[.,](\d+)", value)
    nanos = fraction[1][6:] if fraction else ""
    if any(c != "0" for c in nanos[3:]):
        raise ValueError("时间精度不能高于纳秒")
    ns = _time_ns(dt) + int(nanos[:3].ljust(3, "0"))
    if not 0 < ns <= 4_102_444_800_000 * NS_PER_MS:
        raise ValueError("时间超出支持范围")
    return ns


def utc_ms(value, *, floor=False):
    ns = _utc_ns(value)
    return ns // NS_PER_MS if floor else _ceil_ms(ns)


def _check_observation(raw, observed_ns):
    # endDate/startDate are contractual and may legitimately be in the future.
    # A later version timestamp on the snapshot itself is different.
    for key in ("createdAt", "updatedAt"):
        if raw.get(key) and _utc_ns(raw[key]) > observed_ns:
            raise ValueError(f"官方资料 {key} 晚于声明的观测时间，不能回填旧时段")


def asset_id(blob):
    if not isinstance(blob, bytes) or len(blob) != 32:
        raise ValueError("档案合约 ID 无效")
    return str(int.from_bytes(blob, "big"))


def condition_id(string):
    if not isinstance(string, str) or len(string) != 66 or not string.startswith("0x"):
        raise ValueError("条件 ID 无效")
    return bytes.fromhex(string[2:])


def filtered_rows(path, column, selection, columns):
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    choices = pa.array(list(selection))
    for batch in pq.ParquetFile(path).iter_batches(columns=columns, batch_size=65_536):
        mask = pc.is_in(batch[column], value_set=choices)
        if column == "market":
            mask = pc.and_(mask, pc.is_in(batch["event_type"], value_set=pa.array(sorted(KINDS))))
        selected = batch.filter(mask)
        if column == "market" and selected.num_rows:
            # Avoid floats, local timezone defaults and Python datetime's
            # microsecond truncation when an input carries nanosecond precision.
            stamp = selected.column("timestamp")
            if not pa.types.is_timestamp(stamp.type) or not stamp.type.tz:
                raise ValueError("档案时间须为带时区的时间戳")
            nanos = pc.cast(pc.cast(stamp, pa.timestamp("ns", tz="UTC")), pa.int64())
            selected = selected.set_column(
                selected.schema.get_field_index("timestamp"), "timestamp", nanos
            )
        yield from selected.to_pylist()


def matching_archive(lean, provenance, identities):
    rows = list(filtered_rows(lean, "market", identities, BOOK_COLUMNS))
    if not rows:
        return []
    ordinals = {row["row_ordinal"] for row in rows}
    if len(ordinals) != len(rows):
        raise ValueError(f"{lean.name} 的盘口序号重复")
    aux = {}
    for row in filtered_rows(provenance, "row_ordinal", ordinals, PROVENANCE_COLUMNS):
        ordinal = row["row_ordinal"]
        if ordinal in aux:
            raise ValueError(f"{provenance.name} 的档案序号重复")
        aux[ordinal] = row
    if aux.keys() != ordinals:
        raise ValueError(f"{lean.name} 和 provenance 文件不匹配")
    result = []
    for row in rows:
        order = aux[row["row_ordinal"]]
        stamp = row["timestamp"]
        lag = row["recv_lag_ms"]
        if type(stamp) is not int or type(lag) is not int or type(order["sequence"]) is not int:
            raise ValueError("盘口缺少有效时间或档案序号")
        venue = stamp // NS_PER_MS
        received = stamp + lag * NS_PER_MS
        row["epoch"] = order.get("venue_epoch")
        row["seq"] = order.get("venue_seq")
        row["frame"] = next(
            (
                part[key]
                for part in (order, row)
                for key in ("frame_id", "message_id")
                if part.get(key) not in (None, "")
            ),
            None,
        )
        row["witness"] = order.get("source_witness")
        key = (_ceil_ms(received), received, order["sequence"], row["row_ordinal"])
        result.append((key, venue, row, False))
        if row["mirror_dropped"]:
            if (
                type(order.get("twin_seq_delta")) is not int
                or type(order.get("twin_recv_delta_ns")) is not int
            ):
                raise ValueError("档案缺少恢复镜像这笔盘口所需的顺序")
            twin_received = received + order["twin_recv_delta_ns"]
            twin_key = (
                _ceil_ms(twin_received),
                twin_received,
                order["sequence"] + order["twin_seq_delta"],
                row["row_ordinal"],
            )
            result.append((twin_key, venue, row, True))
    return result


def levels(raw, mirror=False):
    return [
        [SCALE - micros(item["price"]) if mirror else micros(item["price"]), micros(item["size"])]
        for item in raw
    ]


def wire_event(raw, tokens_by_condition, observed, venue, mirror):
    kind = raw["event_type"]
    identity = raw["market"]
    pair = tokens_by_condition[identity]
    if kind == "market_resolved":
        # The venue resolution announcement makes this market non-tradable.
        # This is neither official payout confirmation nor evidence of account credit.
        return {
            "type": "market",
            "atMs": observed,
            "tokens": [asdict(replace(t, open=False)) for t in pair],
        }
    token = asset_id(raw["asset_id"])
    ids = [t.token_id for t in pair]
    if token not in ids:
        raise ValueError("档案盘口合约与官方市场资料不一致")
    if mirror:
        token = next(tid for tid in ids if tid != token)
    base = {"atMs": observed, "venueMs": venue, "tokenId": token}
    if kind == "book":
        return base | {
            "type": "book",
            "bids": levels(raw["asks"] if mirror else raw["bids"], mirror),
            "asks": levels(raw["bids"] if mirror else raw["asks"], mirror),
        }
    if kind == "tick_size_change":
        return base | {"type": "tick", "tick": micros(raw["new_tick_size"])}
    side = raw["side"]
    if side not in {"BUY", "SELL"}:
        raise ValueError("档案盘口方向无效")
    price = micros(raw["price"])
    return base | {
        "type": "delta",
        "side": ("SELL" if side == "BUY" else "BUY") if mirror else side,
        "levels": [[SCALE - price if mirror else price, micros(raw["size"])]],
    }


def facts(config, root, identities, first_ns, last_ns):
    """Apply only time-labelled official observations, without fabricating past fields."""
    changes = defaultdict(dict)
    dated_tags = {}
    for item in config.get("metadata", []):
        observed_ns = _utc_ns(item["observedAt"])
        if not first_ns <= observed_ns <= last_ns:
            raise ValueError("市场观测时间超出行情包范围")
        if "officialTags" in item:
            tags = item["officialTags"]
            if observed_ns in dated_tags and dated_tags[observed_ns] != tags:
                raise ValueError("同一时刻的官方栏目名单冲突")
            dated_tags[observed_ns] = tags
        for name in item.get("events", []):
            official = json.loads((root / name).read_text(encoding="utf-8"))
            for event in official if isinstance(official, list) else [official]:
                _check_observation(event, observed_ns)
                normalized = normalize(
                    event,
                    include_independent=True,
                    include_augmented=True,
                    include_v2=True,
                    allow_legacy_ctf=True,
                )
                # normalize omits halted/closed and malformed markets. A fresh
                # observation of such a market invalidates its previous open pair.
                # Absence from an unrelated event is not a close notification.
                pairs = defaultdict(list)
                for token in normalized:
                    pairs[condition_id(token.condition_id)].append(token)
                for raw in event.get("markets") or ():
                    if not isinstance(raw, dict) or not raw.get("conditionId"):
                        continue
                    identity = condition_id(raw["conditionId"])
                    if identity not in identities:
                        continue
                    _check_observation(raw, observed_ns)
                    pair = pairs.get(identity)
                    if identity in changes[observed_ns] or (
                        pair and (len(pair) != 2 or len({t.token_id for t in pair}) != 2)
                    ):
                        raise ValueError("同一时刻的官方市场资料没有恰好两份合约或有重复")
                    changes[observed_ns][identity] = pair
    return changes, dated_tags


def settlements(config, root, first_ns, last_ns):
    result = defaultdict(list)
    credited = set()
    for entry in config.get("settlements", []):
        observed_ns = _utc_ns(entry["observedAt"])
        if not first_ns <= observed_ns <= last_ns:
            raise ValueError("结算观测时间超出行情包范围")
        raw = json.loads((root / entry["market"]).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("官方结算资料须为单个市场对象")
        _check_observation(raw, observed_ns)
        if ("creditedAt" in entry) != ("tokenId" in entry):
            raise ValueError("结算到账须同时提供 creditedAt 和 tokenId")
        credit_at = None
        if "creditedAt" in entry:
            credited_ns = _utc_ns(entry["creditedAt"])
            if credited_ns < observed_ns:
                raise ValueError("到账时间不能早于结算观测时间")
            credit_at = _ceil_ms(credited_ns)
            identity = condition_id(raw.get("conditionId"))
            if identity in credited:
                raise ValueError("同一市场的结算到账记录重复")
            credited.add(identity)
        result[observed_ns].append((raw, credit_at, entry.get("tokenId")))
    return result


def _hour_files(config, first, last):
    hours = {}
    for entry in config.get("hours", []):
        hour = utc_ms(entry["hour"])
        if hour % HOUR_MS or hour in hours:
            raise ValueError("档案批次须是唯一的 UTC 整点")
        if first // HOUR_MS * HOUR_MS - HOUR_MS <= hour <= last + HOUR_MS:
            hours[hour] = entry["files"]
    return hours


def _timeline(hours, root, wanted, first_ns, last_ns, fact_times):
    # Bucket by *receipt*. A delayed packet (or a mirror with signed skew)
    # can belong on either side of a shard boundary. Read each file only once;
    # one adjacent shard of look-ahead is used for sorting, never for pricing.
    buckets = defaultdict(list)
    start_hour = _ceil_ms(first_ns) // HOUR_MS * HOUR_MS
    last = last_ns // NS_PER_MS
    for observed_ns in fact_times:
        if first_ns <= observed_ns <= last_ns:
            at = _ceil_ms(observed_ns)
            # The shorter sort key wins exact ties with quotes, never earlier
            # receipts which merely round up to this same replay millisecond.
            buckets[at // HOUR_MS * HOUR_MS].append(((at, observed_ns), None, "facts", False))
    for hour in range(start_hour - HOUR_MS, last + HOUR_MS + 1, HOUR_MS):
        for files in hours.get(hour, ()):
            for entry in matching_archive(root / files["lean"], root / files["provenance"], wanted):
                at, received_ns = entry[0][:2]
                if first_ns <= received_ns <= last_ns:
                    bucket = at // HOUR_MS * HOUR_MS
                    if abs(bucket - hour) > HOUR_MS:
                        raise ValueError("盘口接收时间与所列档案小时相差超过一小时")
                    buckets[bucket].append(entry)
        ready = hour - HOUR_MS
        if ready < start_hour:
            continue
        timeline = buckets.pop(ready, [])
        if not hours.get(ready):
            boundary_ns = max(ready * NS_PER_MS, first_ns)
            timeline.append(((_ceil_ms(boundary_ns), boundary_ns), None, "gap", False))
        timeline.sort(key=lambda item: item[0])
        yield from timeline
        del timeline


class _ArchiveFeed:
    """Use the public feed's per-asset sequence gates, without retaining L2 depth."""

    def __init__(self):
        self.feed = MarketFeed()
        self.books = {}
        self.tokens = {}

    def disconnect(self, ids):
        for tid in ids:
            self.books[tid].disconnect()

    def reset(self, ids):
        ids = [tid for tid in ids if tid in self.books]
        # An explicit archive gap is a new subscription boundary. Keep sequence
        # floors on numbered snapshots; a fresh legacy baseline is still allowed.
        self.feed.begin_resync(self, ids)
        self.feed.resync_sent(self, ids)

    def observe(self, event, raw):
        tid = event["tokenId"]
        if event["type"] == "tick":
            self.reset([tid])
            return event
        if tid not in self.books:
            self.books[tid] = Book()
        book = self.books[tid]
        ts = event["venueMs"] * NS_PER_MS
        seq, epoch = raw["seq"], raw["epoch"]
        if seq is not None and not epoch:
            raise ValueError("档案交易所行情序号缺少发布周期")
        position = {"seq": seq, "epoch": epoch}
        if event["type"] == "book":
            accepted = self.feed.snapshot(self, tid, position, ts)
            if accepted is None:
                return None
            if isinstance(accepted, set):
                return {"type": "gap", "atMs": event["atMs"], "tokenIds": [tid]}
            book.ready = True
            book.timestamp = max(book.timestamp, ts) if epoch else ts
        else:
            if not book.ready and not book._feed_resync and epoch:
                # Even before the first snapshot, remember the latest sequence
                # so a late baseline cannot roll back changes already observed.
                self.feed.begin_resync(self, [tid])
                self.feed.resync_sent(self, [tid])
            change = position | {"asset_id": tid, "side": event["side"]}
            msg = {"market": self.tokens[tid].condition_id, "price_changes": [change]}
            kept, resync = self.feed.changes(self, {tid}, msg, ts)
            if resync:
                return {"type": "gap", "atMs": event["atMs"], "tokenIds": [tid]}
            if not kept["price_changes"] and book.ready:
                return None
            if book.ready:
                book.timestamp = max(book.timestamp, ts)
        # A numbered stream may have small venue clock regressions. Match the
        # monotone book clock used by MarketService, without changing atMs.
        if epoch and book.ready:
            event["venueMs"] = book.timestamp // NS_PER_MS
        return event


def _frame_key(entry):
    key, venue, row, _ = entry
    if not isinstance(row, dict) or row["event_type"] != "price_change" or row["frame"] is None:
        return None
    return key[0], venue, row["market"], row["witness"], row["frame"]


def _frame_groups(timeline):
    # A later fragment of the same message invalidates the earlier boundary.
    # Inspect only this receive millisecond, never rearrange intervening rows.
    for _, entries in groupby(timeline, lambda entry: entry[0][0]):
        groups = []
        seen = set()
        complete = True
        for key, group in groupby(entries, _frame_key):
            groups.append((key, list(group)))
            if key is not None:
                identity = key[2:]  # market, witness and original message ID
                if identity in seen:
                    complete = False
                seen.add(identity)
        for key, group in groups:
            yield key, group, complete


def _frame_events(events, complete):
    # Explicit IDs only. Different updates in the same millisecond can be
    # unrelated. Without an ID the engine defers decisions, not book updates.
    pending = []
    blocked = set()
    for event in events:
        if event["type"] == "gap":
            blocked.update(event["tokenIds"])
            yield event
        else:
            pending.append(event)
    pending = [e for e in pending if e["tokenId"] not in blocked]
    if pending:
        yield {
            "type": "delta_batch",
            "frameComplete": complete,
            "atMs": pending[0]["atMs"],
            "venueMs": max(e["venueMs"] for e in pending),
            "changes": [{key: e[key] for key in ("tokenId", "side", "levels")} for e in pending],
        }


def records(config, root):
    first_ns, last = _utc_ns(config["start"]), utc_ms(config["end"], floor=True)
    first, last_ns = _ceil_ms(first_ns), last * NS_PER_MS
    if last <= first:
        raise ValueError("结束时间须晚于开始时间")
    wanted = {condition_id(s) for s in config["conditions"]}
    if not wanted:
        raise ValueError("请声明历史回测中应覆盖的市场")
    hours = _hour_files(config, first, last)
    updates, dated_tags = facts(config, root, wanted, first_ns, last_ns)
    payouts = settlements(config, root, first_ns, last_ns)
    tokens_by_condition = {}
    feed = _ArchiveFeed()
    metadata_markets = {key for batch in updates.values() for key, pair in batch.items() if pair}
    notes = [
        f"声明 {len(wanted)} 个条件；其中 {len(wanted - metadata_markets)} 个缺可用官方市场资料。",
        "Pendulum Flow v3.1 历史盘口档案仅覆盖清单内的市场。请另行核对档案缺口和当时可见的市场。",
        "官方市场资料从记录的观测时刻生效。结算结果确认应收金额，到账记录决定资金何时可用。",
        "消息标识缺失或同一毫秒内出现交错分片时，推迟到该毫秒末评估。档案序号不等于交易所序号。",
        "交易所时钟允许小幅领先记录机；缺交易所发布周期和序号的旧资料无法自动检出缺号。",
    ]
    if not dated_tags and config.get("officialTags"):
        notes.append("使用清单声明在起点即已知且全期有效的官方栏目，请确认未采用期末名单。")
    notes.extend(config.get("notes", []))
    yield {
        "type": "header",
        "version": 1,
        "source": config.get("source", "Pendulum Flow v3.1"),
        "startMs": first,
        "endMs": last,
        "coverage": "partial",
        "evaluationPolicy": "end_of_millisecond",
        "notes": notes,
    }
    tags = [] if dated_tags else config.get("officialTags", [])
    manual_gaps = {_utc_ns(gap) for gap in config.get("gaps", [])}
    fact_times = updates.keys() | payouts.keys() | manual_gaps | dated_tags.keys()
    archive_events = 0
    closed = set()
    credits = []
    timeline = _timeline(hours, root, wanted, first_ns, last_ns, fact_times)
    for frame_key, entries, complete in _frame_groups(timeline):
        frame = []
        for key, venue, row, mirror in entries:
            at, observed_ns = key[:2]
            # Account receipts follow *all* market observations at the same time.
            while credits and credits[0][0] < at:
                yield heappop(credits)[2]
            if row == "facts":
                batch = []
                for identity, pair in updates.get(observed_ns, {}).items():
                    old = tokens_by_condition.get(identity)
                    if pair is None:
                        if not old or not old[0].open:
                            continue
                        pair = [replace(t, open=False) for t in old]
                    elif identity in closed:
                        # A resolution received before registration is terminal.
                        # Keep the identity for later official settlement only.
                        if old:
                            continue
                        pair = [replace(t, open=False) for t in pair]
                    if old:
                        if {t.token_id for t in old} != {t.token_id for t in pair}:
                            raise ValueError("同一市场的合约身份发生改变")
                        if not pair[0].open or not old[0].open or old[0].tick != pair[0].tick:
                            feed.reset(t.token_id for t in pair)
                    tokens_by_condition[identity] = pair
                    feed.tokens.update((t.token_id, t) for t in pair)
                    batch.extend(asdict(t) for t in pair)
                tags = dated_tags.get(observed_ns, tags)
                if batch or observed_ns in dated_tags:
                    yield {"type": "market", "atMs": at, "tokens": batch, "officialTags": tags}
                for raw, credit_at, token_id in payouts.get(observed_ns, []):
                    condition = raw.get("conditionId")
                    pair = tokens_by_condition.get(condition_id(condition))
                    mapping = resolution(raw, pair[0], known_tokens=pair) if pair else None
                    if not mapping or set(mapping) != {t.token_id for t in pair}:
                        raise ValueError("官方结算不完整、身份不匹配或未确认")
                    if credit_at is not None:
                        if not isinstance(token_id, str) or token_id not in mapping:
                            raise ValueError("到账合约与官方结算不匹配")
                        if credit_at <= last:
                            credit = {
                                "type": "settlement_credit",
                                "atMs": credit_at,
                                "conditionId": condition,
                                "tokenId": token_id,
                                "protocolVersion": pair[0].protocol_version,
                            }
                            heappush(credits, (credit_at, condition, credit))
                    closed.add(condition_id(condition))
                    yield {
                        "type": "settlement",
                        "atMs": at,
                        "conditionId": condition,
                        "protocolVersion": pair[0].protocol_version,
                        "payouts": mapping,
                    }
                if observed_ns in manual_gaps:
                    feed.reset(feed.books)
                    yield {"type": "gap", "atMs": at}
                continue
            if row == "gap":
                feed.reset(feed.books)
                yield {"type": "gap", "atMs": at}
                continue
            identity = row["market"]
            if identity in closed:
                continue
            if venue > at + backtest_engine.MAX_VENUE_LEAD_MS:
                raise ValueError("盘口交易所时间过度领先接收时间，请核对时钟和接收延迟")
            if row["event_type"] == "market_resolved":
                closed.add(identity)
                if identity in tokens_by_condition:
                    yield wire_event(row, tokens_by_condition, at, venue, mirror)
                continue
            pair = tokens_by_condition.get(identity)
            if not pair or not pair[0].open:
                continue
            event = feed.observe(wire_event(row, tokens_by_condition, at, venue, mirror), row)
            if event is None:
                continue
            archive_events += 1
            if frame_key is None:
                yield event
            else:
                if len(frame) >= 65_536:
                    raise ValueError("单个档案消息包含过多行情变更")
                frame.append(event)
        if frame:
            yield from _frame_events(frame, complete)
    if not archive_events:
        raise ValueError("数据中没有任何已登记市场的有效盘口事件")
    while credits:
        yield heappop(credits)[2]


def prepare(manifest, output):
    manifest, output = Path(manifest), Path(output)
    config = json.loads(manifest.read_text(encoding="utf-8"))
    # The source files are local and the only output is the requested new tape.
    if output.exists() or output.is_symlink():
        raise ValueError("输出文件已存在，请指定新路径")
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=output.parent, prefix=".pm-archive-", delete=False
    ) as stream:
        temp = Path(stream.name)
        try:
            for row in records(config, manifest.parent):
                print(
                    json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
                    file=stream,
                )
            stream.close()
            os.link(temp, output)
        finally:
            temp.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="回测范围、数据文件及观测时间 JSON")
    parser.add_argument("output", type=Path, help="输出 .ndjson 行情包路径")
    args = parser.parse_args(argv)
    try:
        prepare(args.manifest, args.output)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        parser.exit(2, f"生成行情包失败：{exc}\n")


if __name__ == "__main__":
    main()
