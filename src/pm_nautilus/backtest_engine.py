"""Replay time-ordered public market observations through isolated TEST execution."""

import gzip
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from nautilus_trader.common.component import TestClock
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderDenied, OrderFilled

from .config import SAFE_INTEGER, SCALE, Preferences, micros, units
from .order_terms import SUPPORTED_CLOB_TICKS
from .redemption import RedemptionService
from .rules import Fees, Token
from .store import Store
from .test_runtime import create_runtime
from .views import portfolio_view

NS_PER_MS = 1_000_000
CONTROL_MS = 5_000
MAX_VENUE_LEAD_MS = 1_000
MINUTE_MS = 60_000
MAX_WINDOW_MS = 366 * 24 * 60 * MINUTE_MS
MAX_TIME_MS = 4_102_444_800_000  # 2100-01-01 UTC; stay within native timestamp bounds.
MAX_LINE_BYTES = 16 * 1024 * 1024
MAX_FILLS_RETURNED = 5_000
MAX_CURVE_POINTS = 1_000


class UnsupportedReplayFormat(ValueError):
    """A partial order book from a legacy recording cannot be replayed as full depth."""

    def __init__(self):
        super().__init__("该文件不符合历史盘口格式，请导入标准 NDJSON 行情包或其 gzip 压缩文件")


@contextmanager
def open_replay_input(path):
    """Inspect content rather than the extension. Uploads use a common suffix."""
    path = Path(path)
    if path.is_dir():
        raise ValueError("请选择单个 NDJSON 或 gzip 历史行情文件")
    with path.open("rb") as raw:
        if raw.peek(2)[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=raw) as stream:
                yield stream
        else:
            yield raw


def _integer(value, name, minimum=0, maximum=SAFE_INTEGER):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须为 {minimum}–{maximum} 的整数")
    return value


def _string(value, name, max_length=256):
    if (
        type(value) is not str
        or not value.strip()
        or len(value) > max_length
        or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)
    ):
        raise ValueError(f"{name} 无效")
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("回测数据含重复字段")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("回测数据含非法数字")


def _lines(source):
    if not hasattr(source, "readline"):
        yield from source
        return
    while line := source.readline(MAX_LINE_BYTES + 1):
        yield line


def _records(source):
    for number, line in enumerate(_lines(source), 1):
        try:
            if not isinstance(line, (str, bytes)) or len(line) > MAX_LINE_BYTES:
                raise ValueError("单行回测数据超长或编码无效")
            if not line.strip():
                continue
            row = json.loads(
                line, object_pairs_hook=_unique_object, parse_constant=_invalid_constant
            )
            if not isinstance(row, dict):
                raise ValueError("回测数据行必须是 JSON 对象")
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"回测数据第 {number} 行无效：{exc}") from exc
        raw = line if isinstance(line, bytes) else line.encode("utf-8")
        yield number, row, raw.rstrip(b"\r\n") + b"\n"


def validate_header(data):
    """Read the declared observation window and scope from a versioned header."""
    if "captureScope" in data or data.get("type") == "capture_segment":
        raise UnsupportedReplayFormat()
    if data.get("type") != "header" or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("回测数据须以 version=1 的 header 开头")
    source = _string(data["source"], "数据来源")
    start = _integer(data["startMs"], "数据开始时间", 1, MAX_TIME_MS)
    end = _integer(data["endMs"], "数据结束时间", start + 1, MAX_TIME_MS)
    status = data.get("coverage", "unknown")
    if status not in ("unknown", "partial", "scoped"):
        raise ValueError("未知的数据覆盖标记")
    if data.get("evaluationPolicy", "event") not in ("event", "end_of_millisecond"):
        raise ValueError("未知的行情评估时序")
    notes = data.get("notes", [])
    if type(notes) is not list or len(notes) > 50:
        raise ValueError("数据说明无效")
    return source, start, end, status, [_string(n, "数据说明", 1000) for n in notes]


def _levels(rows, name):
    if type(rows) is not list or len(rows) > 10_000:
        raise ValueError(f"{name} 必须是盘口档位数组")
    result = []
    seen = set()
    for pair in rows:
        if type(pair) is not list or len(pair) != 2:
            raise ValueError(f"{name} 档位必须是 [价格, 数量]")
        price = _integer(pair[0], "档位价格", 1, SCALE - 1)
        size = _integer(pair[1], "档位数量")
        if price in seen:
            raise ValueError(f"{name} 含重复档位")
        seen.add(price)
        result.append((price, size))
    return result


def _token(data):
    if type(data) is not dict:
        raise ValueError("市场合约资料必须是对象")
    data = dict(data)
    for key in ("token_id", "event_id", "market_id", "condition_id", "direction"):
        _string(data[key], key)
    for key in ("opened_ns", "ends_ns", "game_start_ns"):
        if key != "game_start_ns" or data.get(key) is not None:
            _integer(data[key], key, maximum=MAX_TIME_MS * NS_PER_MS)
    if data["ends_ns"] <= data["opened_ns"]:
        raise ValueError("市场结束时间必须晚于开始时间")
    _integer(data["result_count"], "市场结果数", 2, 100_000)
    _integer(data["min_size"], "最小下单量", 1)
    _integer(data["tick"], "价格档位", 1, SCALE - 1)
    for key in ("neg_risk", "open", "independent_market", "augmented_neg_risk"):
        if key in data and type(data[key]) is not bool:
            raise ValueError(f"{key} 必须为布尔值")
    for key in ("category_ids", "category_labels"):
        items = data.get(key, [])
        if type(items) is not list or len(items) > 1024:
            raise ValueError("市场栏目必须是字符串数组")
        data[key] = tuple(_string(item, key, 256) for item in items)
    for key in ("event_title", "question", "slug"):
        if data.get(key, "") != "":
            _string(data[key], key, 4096)
    fees = data["fees"]
    if type(fees) is not dict:
        raise ValueError("市场费率必须为对象")
    if fees.get("enabled") is True and not {"rate", "exponent"} <= fees.keys():
        raise ValueError("启用费用时必须明确提供费率 rate 和指数 exponent")
    _integer(fees.get("rate", 0), "市场费率", maximum=SCALE)
    data["fees"] = Fees(**fees)
    return Token(**data)


class Replay:
    def __init__(
        self,
        runtime,
        clock,
        start,
        end,
        coverage,
        notes,
        *,
        checkpoint,
        evaluation_policy="event",
        unverifiable_claims=0,
    ):
        self.runtime = runtime
        self.clock = clock
        self.start = start
        self.end = end
        self.initial_capital = runtime.store.get("initial_capital")
        self.starting_cash = runtime.cash()
        self.starting_positions = self._open_positions()
        self.baseline_realized = runtime.business["realized"]
        self.checkpoint = checkpoint
        self.unverifiable_claims = unverifiable_claims
        self.evaluation_policy = evaluation_policy
        self.pending_at = None
        self.pending_unframed = False
        self.venue_leads = self.max_venue_lead_ms = 0
        self.order_denied = self.submit_rate_denied = 0
        self.first_rate_denial = self.last_rate_denial = None
        self.fill_questions = {}
        self.fill_after_seq = runtime.store.db.execute(
            "SELECT coalesce(max(seq), 0) FROM native_events"
        ).fetchone()[0]
        self.redemption = RedemptionService(runtime, None)
        self.credited = {
            condition
            for condition, claim in runtime.business["claims"].items()
            if claim["state"] == "CREDITED"
        }
        self.unmatched_credits = 0
        self.resolved = {
            condition: claim["payouts"] for condition, claim in runtime.business["claims"].items()
        }
        self.started = False
        self.next_tick = start + CONTROL_MS
        sample_minutes = max(1, -(-(end - start) // ((MAX_CURVE_POINTS - 2) * MINUTE_MS)))
        self.sample_every = sample_minutes * MINUTE_MS
        self.next_sample = start
        self.equity = []
        self.coverage = coverage
        self.notes = notes
        self.market_ids = {token.market_id for token in runtime.tokens.values()}
        self.book_ids = set()
        self.waiting_snapshot = set()
        self.finalized_tokens = {
            token.token_id for token in runtime.tokens.values() if not token.open
        }
        self.first_book = self.last_book = None
        self.gap_count = self.ignored_deltas = self.ignored_snapshots = 0
        self.unsupported_ticks = set()
        self.tick_at = runtime.store.get("unsupported_tick_timestamps", {})
        self.tick_floor = {}
        self.ignored_ticks = 0
        self.gap_since_sample = False
        self.events = Counter()
        # Subscribe only after native checkpoint recovery. Count this run's
        # denials and freeze UI labels at execution, even within one millisecond.
        runtime.native.bus.subscribe("events.order.*", self._on_order)

    def _on_order(self, event):
        if isinstance(event, OrderDenied):
            self.order_denied += 1
            if event.reason == "Exceeded MAX_ORDER_SUBMIT_RATE":
                self.submit_rate_denied += 1
                self.last_rate_denial = event.ts_event // NS_PER_MS
                if self.first_rate_denial is None:
                    self.first_rate_denial = self.last_rate_denial
        elif isinstance(event, OrderFilled) and len(self.fill_questions) < MAX_FILLS_RETURNED:
            tid = self.runtime.instrument_tokens[str(event.instrument_id)]
            self.fill_questions[str(event.id)] = self.runtime.tokens[tid].question[:256]

    def _open_positions(self):
        # As on the TEST dashboard, pending redemption is a separate asset.
        settled = set(self.runtime.business["settled"])
        return sum(
            cycle["quantity"] > 0
            and self.runtime.tokens[cycle["token_id"]].condition_id not in settled
            for cycle in self.runtime.business["cycles"].values()
        )

    def _set_time(self, at):
        # set_time alone never fires the native risk throttler's release
        # callback. Step through deadlines so callbacks can schedule further
        # timers using their own time, before the next quote or control pass.
        target = at * NS_PER_MS
        while self.clock.timer_count:
            due = min(self.clock.next_time_ns(name) for name in self.clock.timer_names)
            if due > target:
                break
            for handler in self.clock.advance_time(due):
                handler.handle()
        self.clock.set_time(target)

    def _start(self):
        self._set_time(self.start)
        if self.runtime.status != "RUNNING":
            self.runtime.start()
        self.started = True

    def _protect_market(self, token):
        self.runtime.market_availability[token.token_id] = {
            "status": "UNAVAILABLE",
            "marketId": token.market_id,
            "conditionId": token.condition_id,
        }
        self.runtime.disconnect([token.token_id])
        self.waiting_snapshot.add(token.token_id)

    def _market(self, row, venue):
        runtime = self.runtime
        entries = row["tokens"]
        if type(entries) is not list:
            raise ValueError("tokens 必须是数组")
        tokens = [_token(raw) for raw in entries]
        seen = set()
        for index, token in enumerate(tokens):
            old = runtime.tokens.get(token.token_id)
            if token.token_id in seen:
                raise ValueError("同一批市场资料含重复合约")
            seen.add(token.token_id)
            token.check_update(old)
            if old and (token.market_id, token.condition_id, token.event_id, token.direction) != (
                old.market_id,
                old.condition_id,
                old.event_id,
                old.direction,
            ):
                raise ValueError("历史合约身份发生改变")
            self.market_ids.add(token.market_id)
            if token.condition_id in self.resolved and token.open:
                raise ValueError("已确认结算的合约不能重新开放")
            if old and old.tick != token.tick:
                if not self._accept_tick(old, token.tick, venue):
                    # A delayed update can still contain a closure or new
                    # fees. Discard only its superseded price grid.
                    tokens[index] = token = replace(token, tick=old.tick)
            elif old is None and token.tick not in SUPPORTED_CLOB_TICKS:
                self.tick_at[token.token_id] = max(venue, self.tick_at.get(token.token_id, 0))
            if not token.open:
                self._protect_market(token)
                self.finalized_tokens.add(token.token_id)
            elif token.tick not in SUPPORTED_CLOB_TICKS:
                self.unsupported_ticks.add(token.token_id)
                self._protect_market(token)
            else:
                if old and (
                    not old.open
                    or old.tick != token.tick
                    or token.token_id in runtime.market_availability
                ):
                    runtime.disconnect([token.token_id])
                    self.waiting_snapshot.add(token.token_id)
                runtime.market_availability.pop(token.token_id, None)
                self.finalized_tokens.discard(token.token_id)
        tags = row.get("officialTags")
        if tags is not None:
            if type(tags) is not list or len(tags) > 100_000:
                raise ValueError("officialTags 必须是字符串数组")
            tags = [_string(tag, "官方栏目ID") for tag in tags]
        runtime.add_tokens(tokens, tags)

    def _named_token(self, row):
        token_id = _string(row["tokenId"], "tokenId")
        if token_id not in self.runtime.tokens:
            raise ValueError("盘口或 tick 在市场资料出现前引用了合约")
        return self.runtime.tokens[token_id]

    def _accept_tick(self, token, tick, venue, old_tick=None):
        # Match MarketService._new_tick and _reset_tick_book. At equal
        # timestamps an unsupported grid wins over any attempted recovery.
        tid = token.token_id
        previous = self.tick_at.get(tid, 0)
        supported = tick in SUPPORTED_CLOB_TICKS
        if (previous and (venue < previous or (venue == previous and supported))) or (
            token.tick not in SUPPORTED_CLOB_TICKS
            and supported
            and (not previous or not venue or (old_tick is not None and old_tick != token.tick))
        ):
            self.ignored_ticks += 1
            return False
        self.tick_at[tid] = venue
        if tick == token.tick:
            return False
        if supported:
            self.tick_floor[tid] = max(venue + 1, self.tick_floor.get(tid, 0))
        else:
            self.tick_floor.pop(tid, None)
        return True

    def _tick_size(self, row, venue):
        token = self._named_token(row)
        tick = _integer(row["tick"], "价格档位", 1, SCALE - 1)
        old_tick = (
            _integer(row["oldTick"], "变更前价格档位", 1, SCALE - 1) if "oldTick" in row else None
        )
        if not self._accept_tick(token, tick, venue, old_tick):
            return
        self.runtime.disconnect([token.token_id])
        self.waiting_snapshot.add(token.token_id)
        updated = replace(token, tick=tick)
        if tick not in SUPPORTED_CLOB_TICKS:
            self.unsupported_ticks.add(token.token_id)
            self._protect_market(updated)
        elif token.open and token.condition_id not in self.resolved:
            self.runtime.market_availability.pop(token.token_id, None)
        self.runtime.add_tokens([updated])

    def _book(self, row, at, venue):
        token = self._named_token(row)
        tid = token.token_id
        bids, asks = _levels(row["bids"], "买盘"), _levels(row["asks"], "卖盘")
        # A disconnect clears readiness but retains the last accepted venue
        # clock. A delayed pre-gap snapshot must not re-enable that market.
        book = self.runtime.books[tid]
        floor = self.tick_floor.get(tid)
        if (
            self.runtime.market_is_unavailable(tid)
            or venue < book.timestamp
            or (
                floor is not None
                and (
                    venue < floor
                    or any(p % token.tick for side in (bids, asks) for p, q in side if q)
                )
            )
        ):
            self.ignored_snapshots += 1
            return False
        self.runtime.book(tid, bids, asks, venue, drain=False)
        self.tick_floor.pop(tid, None)
        self.book_ids.add(tid)
        self.waiting_snapshot.discard(tid)
        self.first_book = at if self.first_book is None else self.first_book
        self.last_book = at
        return True

    def _deltas(self, changes, venue, at):
        runtime = self.runtime
        if type(changes) is not list or not changes:
            raise ValueError("changes 必须是非空数组")
        for change in changes:
            if type(change) is not dict:
                raise ValueError("盘口增量必须是对象")
            if "bidCovered" in change or "invalidGrid" in change:
                raise UnsupportedReplayFormat()
            if "atMs" in change:
                _integer(change["atMs"], "增量 atMs 必须与整帧一致", at, at)
            if "venueMs" in change:
                frame_ms = venue // NS_PER_MS
                _integer(change["venueMs"], "增量 venueMs 必须与整帧一致", frame_ms, frame_ms)
            token = self._named_token(change)
            tid = token.token_id
            side = change["side"]
            if side not in ("BUY", "SELL"):
                raise ValueError("盘口增量方向必须为 BUY 或 SELL")
            side = "BID" if side == "BUY" else "ASK"
            levels = _levels(change["levels"], "盘口增量")
            if runtime.market_is_unavailable(tid):
                self.ignored_deltas += 1
                continue
            book = runtime.books[tid]
            previous = runtime.shadow_depth(book)
            if not book.delta(side, levels, venue):
                self.ignored_deltas += 1
                continue
            book._observed_ns = at * NS_PER_MS
            runtime.checkpoint_shadow(tid, previous)
            runtime.native.feed_delta(token, book, side, levels)
            runtime.dirty.add(runtime.cycle_id(token))
            self.last_book = at

    def _gap(self, row):
        ids = row.get("tokenIds", [])
        if type(ids) is not list:
            raise ValueError("tokenIds 必须是数组，空数组表示全体合约")
        ids = {_string(tid, "tokenId") for tid in ids} or set(self.runtime.tokens)
        if ids - self.runtime.tokens.keys():
            raise ValueError("断流记录引用了未知合约")
        self.runtime.disconnect(ids)
        self.waiting_snapshot.update(ids - self.finalized_tokens)
        self.gap_count += 1
        self.gap_since_sample = True

    def _settle(self, row):
        runtime = self.runtime
        condition = _string(row["conditionId"], "conditionId")
        tokens = runtime.condition_token_ids(condition)
        payout = row["payouts"]
        # Existing tapes only describe CTF win/loss or 50/50. New official
        # observations bind both assets to a protocol and may include LFMP.
        version = row.get("protocolVersion", "v1")
        if (
            type(payout) is not dict
            or len(tokens) != 2
            or set(payout) != set(tokens)
            or any(runtime.tokens[tid].protocol_version != version for tid in tokens)
            or any(type(p) is not int or not 0 <= p <= SCALE for p in payout.values())
            or sum(payout.values()) != SCALE
            or (
                "protocolVersion" not in row
                and sorted(payout.values()) not in ([0, SCALE], [SCALE // 2, SCALE // 2])
            )
        ):
            raise ValueError("结算协议、合约身份或兑付比例无效")
        if condition in self.resolved:
            if self.resolved[condition] != payout:
                raise ValueError("同一市场的确认结算结果冲突")
            return False
        self.resolved[condition] = payout
        updated = [replace(runtime.tokens[tid], open=False) for tid in tokens]
        for token in updated:
            self._protect_market(token)
        self.finalized_tokens.update(tokens)
        self.waiting_snapshot.difference_update(tokens)
        runtime.add_tokens(updated)
        for token in updated:
            self.redemption.identify(token, payout)
        claim = runtime.business["claims"].get(condition)
        if claim is not None:
            # A public result confirms the receivable, never its cash availability.
            self._confirm(claim)
        return True

    def _confirm(self, claim):
        change = dict(claim, state="CONFIRMED")
        if "identified_at_ns" in claim:
            change["confirmed_at_ns"] = self.runtime.now
        self.redemption._save_claim(claim, change)

    def _credit(self, row, at):
        """Use the observed availability time and the simulated account's own rights."""
        runtime = self.runtime
        condition = _string(row["conditionId"], "conditionId")
        tid = _string(row["tokenId"], "tokenId")
        token = runtime.tokens.get(tid)
        if condition not in self.resolved:
            raise ValueError("结算到账前缺少确认结果")
        if condition in self.credited:
            raise ValueError("同一市场重复结算到账")
        if (
            token is None
            or tid not in self.resolved[condition]
            or token.condition_id != condition
            or token.protocol_version != row.get("protocolVersion")
        ):
            raise ValueError("结算到账的合约、市场或协议不匹配")
        if row.keys() - {"type", "atMs", "conditionId", "tokenId", "protocolVersion"}:
            raise ValueError("结算到账只接受时间和身份字段，金额由回测持仓计算")
        self.credited.add(condition)
        claim = runtime.business["claims"].get(condition)
        if claim is None or claim["token_id"] != tid:
            # Parameter variations may own a different outcome or have no position.
            self.unmatched_credits += 1
            return
        if claim["state"] not in {"IDENTIFIED", "CONFIRMED"}:
            raise ValueError("当前权利不能结算到账")
        # At a control boundary the strategy pass precedes the account credit.
        # Equal-time market rows otherwise retain input order. Never inject a
        # second strategy pass just because cash has arrived.
        if self.started and at == self.next_tick:
            self._control_tick()
        if claim["state"] == "IDENTIFIED":
            self._confirm(claim)
        runtime.settlement_fill(claim)
        if runtime.business["claims"][condition]["state"] != "CREDITED":
            raise ValueError("结算到账未完成，无法继续回测")

    def _venue_time(self, row, at):
        venue = _integer(row.get("venueMs", at), "盘口时间", maximum=MAX_TIME_MS)
        lead = venue - at
        if lead > MAX_VENUE_LEAD_MS:
            raise ValueError(f"venueMs 领先接收时间 atMs 超过 {MAX_VENUE_LEAD_MS} 毫秒")
        if lead > 0:
            self.venue_leads += 1
            self.max_venue_lead_ms = max(self.max_venue_lead_ms, lead)
        return venue * NS_PER_MS

    def _flush(self):
        if self.pending_at is not None:
            self.pending_at = None
            self.pending_unframed = False
            self.runtime.drain()
            if self.runtime.faulted:
                raise ValueError("回测账本发生错误")

    def event(self, row, at):
        kind = row["type"]
        if kind in (
            "scope",
            "control",
            "pulse",
            "availability",
            "book_batch",
            "touch",
            "capture_segment",
            "capture_end",
        ) or not row.keys().isdisjoint(
            (
                "captureScope",
                "bidCovered",
                "invalidGrid",
                "tokenRefs",
                "detached",
                "touches",
                "books",
            )
        ):
            raise UnsupportedReplayFormat()
        self._set_time(at)
        evaluate = False
        frame_complete = row.get("frameComplete", False)
        if "frameComplete" in row and (kind != "delta_batch" or type(frame_complete) is not bool):
            raise ValueError("frameComplete 仅适用于 delta_batch，必须为布尔值")
        if kind == "market":
            self._market(row, self._venue_time(row, at))
            evaluate = True
        elif kind == "book":
            evaluate = self._book(row, at, self._venue_time(row, at))
        elif kind in ("delta", "delta_batch"):
            venue = self._venue_time(row, at)
            self._deltas(row["changes"] if kind == "delta_batch" else [row], venue, at)
            evaluate = True
        elif kind == "gap":
            self._gap(row)
        elif kind == "tick":
            self._tick_size(row, self._venue_time(row, at))
        elif kind == "settlement":
            evaluate = self._settle(row)
        elif kind == "settlement_credit":
            # Never use later credit to fund an earlier quote in this bucket.
            self._flush()
            self._credit(row, at)
        else:
            raise ValueError("不支持的回测事件类型")
        if evaluate:
            self.pending_at = at
            # A verified frame cannot complete an unrelated fragment in this
            # millisecond. drain() evaluates every dirty market together.
            if kind in ("book", "delta", "delta_batch") and not frame_complete:
                self.pending_unframed = True
            if self.evaluation_policy == "event" or (frame_complete and not self.pending_unframed):
                self._flush()
        self.events[kind] += 1
        if self.runtime.faulted:
            raise ValueError("回测账本发生错误")

    def _sample(self, at):
        _, portfolio = portfolio_view(self.runtime, position_limit=0)
        total = portfolio["totalFunds"]
        missing = portfolio["unvaluedPositionCount"]
        last = self.equity[-1] if self.equity else None
        self.equity.append(
            {
                "atMs": at,
                "cash": units(self.runtime.cash()),
                "receivable": portfolio["pendingRedemption"],
                "total": total,
                "pnl": None if total is None else units(micros(total) - self.initial_capital),
                "missingMarkCount": missing,
                "breakBefore": self.gap_since_sample
                or total is None
                or bool(last and last["total"] is None),
            }
        )
        self.gap_since_sample = False

    def _control_tick(self):
        self.runtime.refresh_eligibility()
        self.runtime.drain()
        self.next_tick += CONTROL_MS

    def advance_before(self, at):
        """Run scheduled work strictly before the next observation timestamp."""
        if self.pending_at is not None and self.pending_at < at:
            self._flush()
        # Finish the initial millisecond before trading on warm-up data.
        # A gap, close or replacement snapshot at the boundary takes effect
        # before the first candidate pass. With no warm-up books the original
        # in-file order applies even at the starting millisecond.
        if not self.started and (at > self.start or (at == self.start and not self.book_ids)):
            self._start()
        if not self.started:
            return
        while (boundary := min(self.next_sample, self.next_tick)) < at:
            self._set_time(boundary)
            if boundary == self.next_tick:
                if not self.runtime.tokens:
                    # Before metadata arrives there is no eligibility, claim or
                    # order state to evaluate. Preserve the next control phase.
                    self.next_tick += CONTROL_MS * (-(-(at - boundary) // CONTROL_MS))
                else:
                    self._control_tick()
            if boundary == self.next_sample:
                self._sample(boundary)
                self.next_sample += self.sample_every

    def _fills(self):
        runtime = self.runtime
        rows = runtime.store.db.execute(
            "SELECT payload FROM native_events WHERE kind='OrderFilled' AND seq>? ORDER BY seq",
            (self.fill_after_seq,),
        )
        fills = []
        counts = Counter()
        for (payload,) in rows:
            event = runtime.store.serializer.deserialize(payload)
            side = "BUY" if event.order_side == OrderSide.BUY else "SELL"
            counts[side] += 1
            # Count the whole run but bound the result sent to the browser.
            if len(fills) >= MAX_FILLS_RETURNED:
                continue
            intent = runtime.store.intent(event.client_order_id)
            token = runtime.tokens[intent["token_id"]]
            fills.append(
                {
                    "atMs": event.ts_event // NS_PER_MS,
                    "tokenId": token.token_id,
                    "eventId": token.event_id,
                    "conditionId": token.condition_id,
                    "marketId": token.market_id,
                    "question": self.fill_questions[str(event.id)],
                    "outcome": token.direction,
                    "side": side,
                    "kind": intent["kind"],
                    "price": units(micros(event.last_px.as_decimal())),
                    "quantity": units(event.info["pm_net"]),
                    "fee": units(event.info["pm_fee"]),
                    "amount": units(event.info["pm_amount"]),
                    "limit": units(intent["limit"]),
                }
            )
        return fills, counts

    def result(self, source):
        self.advance_before(self.end + 1)
        if not self.book_ids or (
            self.last_book < self.start
            and not any(book.ready for book in self.runtime.books.values())
        ):
            raise ValueError("所选时段没有可重建的历史盘口")
        if self.equity[-1]["atMs"] < self.end:
            self._set_time(self.end)
            self._sample(self.end)
        validation = self.runtime.validate()
        if not validation["ok"]:
            raise ValueError("回测账本核对失败：" + "、".join(validation["errors"]))
        fills, counts = self._fills()
        ending = self.equity[-1]
        unpriced = sum(p["total"] is None for p in self.equity)
        missing = len(set(self.runtime.tokens) - self.book_ids - self.finalized_tokens)
        pending = sum(
            claim["state"] in {"IDENTIFIED", "CONFIRMED"}
            for claim in self.runtime.business["claims"].values()
        )
        notes = list(self.notes)
        if pending:
            notes.append(
                f"期末有 {pending} 笔结算在所选时段内未见到账，计入应收，不计入可用现金或已实现盈亏。"
            )
        if self.unmatched_credits:
            notes.append(f"{self.unmatched_credits} 条到账记录没有对应的模拟持仓，未增加现金。")
        if self.unverifiable_claims:
            notes.append(
                f"起点备份有 {self.unverifiable_claims} 笔旧应收缺少观测时间，"
                "无法验证其在回测开始时已知。"
            )
        if self.venue_leads:
            notes.append(
                f"{self.venue_leads} 条盘口的场所时钟领先接收时间，"
                f"最大 {self.max_venue_lead_ms} 毫秒，按接收时间回放。"
            )
        if self.order_denied:
            notes.append(
                f"原生风控拒单 {self.order_denied} 次，其中提交频率超限 {self.submit_rate_denied} 次。"
            )
        incomplete = (
            pending
            or self.unverifiable_claims
            or self.gap_count
            or self.waiting_snapshot - self.finalized_tokens
            or unpriced
            or missing
            or self.unsupported_ticks
            or self.ignored_deltas
            or self.ignored_snapshots
            or self.ignored_ticks
            or self.first_book > self.start
        )
        status = "partial" if incomplete else self.coverage
        fill_count = sum(counts.values())
        return {
            "status": "completed",
            "source": source,
            "startMs": self.start,
            "endMs": self.end,
            "startingCash": units(self.starting_cash),
            "initialCapital": units(self.initial_capital),
            "preferences": self.runtime.preferences.model_dump(mode="json"),
            "coverage": {
                "status": status,
                "notes": notes,
                "evaluationPolicy": self.evaluation_policy,
                "candidateBatchNs": self.runtime.CANDIDATE_BATCH_NS,
                "orderDeniedCount": self.order_denied,
                "submitRateDeniedCount": self.submit_rate_denied,
                "firstSubmitRateDeniedAtMs": self.first_rate_denial,
                "lastSubmitRateDeniedAtMs": self.last_rate_denial,
                "venueLeadCount": self.venue_leads,
                "maxVenueLeadMs": self.max_venue_lead_ms,
                "unverifiableClaimCount": self.unverifiable_claims,
                "settlementCreditPolicy": "observed_only",
                "unmatchedCreditCount": self.unmatched_credits,
                "marketCount": len(self.market_ids),
                "tokenCount": len(self.runtime.tokens),
                "bookTokenCount": len(self.book_ids),
                "missingBookTokenCount": missing,
                "waitingSnapshotTokenCount": len(self.waiting_snapshot - self.finalized_tokens),
                "firstBookAtMs": self.first_book,
                "lastBookAtMs": self.last_book,
                "explicitGapCount": self.gap_count,
                "ignoredDeltaCount": self.ignored_deltas,
                "ignoredSnapshotCount": self.ignored_snapshots,
                "ignoredTickCount": self.ignored_ticks,
                "unsupportedTickTokenCount": len(self.unsupported_ticks),
                "unpricedPointCount": unpriced,
                "eventCounts": dict(self.events),
                "emptyStartingPositions": self.starting_positions == 0,
                "checkpointAtMs": self.start if self.checkpoint else None,
                "sampleIntervalMs": self.sample_every,
            },
            "equity": self.equity,
            "fills": fills,
            "summary": {
                "fillCount": fill_count,
                "buyFillCount": counts["BUY"],
                "sellFillCount": counts["SELL"],
                "returnedFillCount": len(fills),
                "fillsTruncated": fill_count > len(fills),
                "realizedPnl": units(self.runtime.business["realized"] - self.baseline_realized),
                "startingPositionCount": self.starting_positions,
                "endingCash": ending["cash"],
                "endingEquity": ending["total"],
                "endingPnl": ending["pnl"],
                "openPositionCount": self._open_positions(),
                "pendingSettlementCount": pending,
                "endingReceivable": ending["receivable"],
            },
        }


def checked_backup(path):
    """Accept an offline exported database, never a copy with committed WAL data."""
    path = Path(path).resolve(strict=True)
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-journal")]
    enabled_journal = any(sidecar.exists() and sidecar.stat().st_size for sidecar in sidecars)
    if not path.is_file() or enabled_journal:
        raise ValueError("仅接受已一致导出的 TEST 1 SQLite 备份，不含活动 WAL／回滚日志")
    return path


def _checkpoint_times(source, as_of_ms):
    """Check observable state, not scheduled dates such as a market's close."""
    cutoff = as_of_ms * NS_PER_MS
    instant = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=as_of_ms)

    def check(value, label):
        if value is None:
            return
        if type(value) is not int or value < 0:
            raise ValueError(f"备份中的{label}时间无效")
        if value > cutoff:
            raise ValueError(f"备份包含晚于回测起点的{label}")

    for key, raw in source.execute(
        "SELECT key, value FROM meta WHERE key IN ('scan', 'unsupported_tick_timestamps')"
    ):
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("备份中的行情时间记录无效")
        if key == "unsupported_tick_timestamps":
            for timestamp in data.values():
                check(timestamp, "价格档位记录")
        else:
            for name, value in data.items():
                observed_at = (
                    name.startswith("last") and name.endswith("At")
                ) or name == "serviceErrorClearedAt"
                if observed_at and value is not None:
                    if not isinstance(value, str):
                        raise ValueError("备份中的行情扫描时间无效")
                    observed = datetime.fromisoformat(value)
                    if observed.tzinfo is None:
                        raise ValueError("备份中的行情扫描时间缺少时区")
                    if observed > instant:
                        raise ValueError("备份包含晚于回测起点的行情扫描")
    if source.execute(
        "SELECT 1 FROM books WHERE json_extract(payload,'$.timestamp') > ? LIMIT 1",
        (cutoff,),
    ).fetchone():
        raise ValueError("备份包含晚于回测起点的盘口快照")
    if source.execute(
        "SELECT 1 FROM intents WHERE json_extract(payload,'$.created') > ? LIMIT 1",
        (cutoff,),
    ).fetchone():
        raise ValueError("备份包含晚于回测起点的订单意图")
    business = Store.read_business(source)
    for target in business["targets"].values():
        check(target.get("created"), "卖出目标")
    for cycle in business["cycles"].values():
        stop = cycle["stop"]
        check(stop.get("first_ns"), "止损观测")
        check(stop.get("last_ns"), "止损观测")
    unverifiable = 0
    for claim in business["claims"].values():
        identified = claim.get("identified_at_ns")
        confirmed = claim.get("confirmed_at_ns")
        check(identified, "结算识别")
        check(confirmed, "结算确认")
        if identified is not None and confirmed is not None and confirmed < identified:
            raise ValueError("备份中结算确认早于识别时间")
        # For a completed legacy claim the native settlement fill already
        # places it before the cutoff. Pending legacy claims have no such proof.
        if claim["state"] != "CREDITED" and (
            identified is None or (claim["state"] == "CONFIRMED" and confirmed is None)
        ):
            unverifiable += 1
    return unverifiable


def _copy_checkpoint(
    path, target, as_of_ms, requested_preferences, starting_cash, *, allow_unverifiable_claims
):
    path = checked_backup(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
        meta = {
            key: json.loads(raw)
            for key, raw in source.execute(
                "SELECT key, value FROM meta WHERE key IN ('mode', 'preferences', 'initial_capital')"
            )
        }
        if meta.get("mode") != "TEST":
            raise ValueError("回测起点备份必须是 TEST 账本")
        if Preferences.model_validate(requested_preferences) != Preferences.model_validate(
            meta["preferences"]
        ):
            raise ValueError("对照 TEST 1 时必须使用备份中的原始参数")
        if micros(starting_cash) != meta["initial_capital"]:
            raise ValueError("对照 TEST 1 时初始本金必须与备份一致")
        if source.execute(
            "SELECT 1 FROM intents WHERE json_extract(payload,'$.terminal') IS NOT 1 LIMIT 1"
        ).fetchone():
            raise ValueError("回测起点备份含有在途订单")
        if source.execute(
            """SELECT 1 FROM native_events
               WHERE max(COALESCE(json_extract(CAST(payload AS TEXT),'$.ts_event'), 0),
                         COALESCE(json_extract(CAST(payload AS TEXT),'$.ts_init'), 0)) > ?
               LIMIT 1""",
            (as_of_ms * NS_PER_MS,),
        ).fetchone():
            raise ValueError("备份包含晚于回测起点的订单事件")
        if (
            source.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='equity_samples'"
            ).fetchone()
            and source.execute(
                "SELECT 1 FROM equity_samples WHERE at_ms>? LIMIT 1", (as_of_ms,)
            ).fetchone()
        ):
            raise ValueError("备份包含晚于回测起点的收益采样")
        unverifiable = _checkpoint_times(source, as_of_ms)
        if unverifiable and not allow_unverifiable_claims:
            raise ValueError("备份中旧应收缺少观测时间，无法验证其在回测起点已知")
        with closing(sqlite3.connect(target)) as isolated:
            source.backup(isolated)
    return unverifiable


def run_backtest(
    source,
    *,
    preferences,
    starting_cash,
    start_ms=None,
    end_ms=None,
    workspace=None,
    checkpoint=None,
    checkpoint_at_ms=None,
    ledger_max_bytes=None,
    candidate_batch_ns=0,
    allow_unverifiable_claims=False,
):
    """Stream observed NDJSON through a scratch ledger, optionally from a TEST backup."""
    records = _records(source)
    _, row, head = next(records, (0, {}, b""))
    # Bind exported results to the actual uncompressed input prefix. Hashing
    # a later record would make an unchanged earlier window look different.
    digest = hashlib.sha256(head)
    try:
        label, data_start, data_end, coverage, notes = validate_header(row)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"回测数据头无效：{exc}") from exc
    _integer(candidate_batch_ns, "候选批次间隔（纳秒）", maximum=10_000_000_000)
    if type(allow_unverifiable_claims) is not bool:
        raise ValueError("允许无法核验的旧应收必须为布尔值")
    start = data_start if start_ms is None else _integer(start_ms, "开始时间", data_start, data_end)
    end = data_end if end_ms is None else _integer(end_ms, "结束时间", start + 1, data_end)
    if not start < end <= start + MAX_WINDOW_MS:
        raise ValueError("回测时间范围须大于零且不超过366天")
    if (checkpoint is None) != (checkpoint_at_ms is None) or (
        checkpoint is not None and (type(checkpoint_at_ms) is not int or checkpoint_at_ms != start)
    ):
        raise ValueError("账本备份的已知取得时间必须等于回测开始时间")
    clock = TestClock()
    clock.set_time((data_start if checkpoint is None else start) * NS_PER_MS)
    with TemporaryDirectory(prefix="pm-backtest-", dir=workspace) as scratch:
        ledger = Path(scratch) / "state.sqlite"
        unverifiable = 0
        if checkpoint is not None:
            unverifiable = _copy_checkpoint(
                checkpoint,
                ledger,
                start,
                preferences,
                starting_cash,
                allow_unverifiable_claims=allow_unverifiable_claims,
            )
        runtime = create_runtime(ledger, clock=clock)
        try:
            runtime.CANDIDATE_BATCH_NS = candidate_batch_ns
            if ledger_max_bytes is not None:
                page_size = runtime.store.db.execute("PRAGMA page_size").fetchone()[0]
                max_bytes = _integer(ledger_max_bytes, "回测账本字节限制", page_size)
                max_pages = max_bytes // page_size
                page_count = runtime.store.db.execute("PRAGMA page_count").fetchone()[0]
                if page_count > max_pages:
                    raise ValueError("初始回测账本超过容量限制")
                runtime.store.db.execute(f"PRAGMA max_page_count={max_pages}")
            if checkpoint is None:
                runtime.update_preferences(preferences, capital=starting_cash)
            replay = Replay(
                runtime,
                clock,
                start,
                end,
                coverage,
                notes,
                checkpoint=checkpoint,
                evaluation_policy=row.get("evaluationPolicy", "event"),
                unverifiable_claims=unverifiable,
            )
            previous = data_start
            for number, record, raw in records:
                try:
                    at = _integer(record["atMs"], "观测时间", previous, data_end)
                    if at > end:
                        break
                    digest.update(raw)
                    previous = at
                    if checkpoint is not None and at < start:
                        continue
                    replay.advance_before(at)
                    replay.event(record, at)
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f"回测数据第 {number} 行无效：{exc}") from exc
            result = replay.result(label)
            result["coverage"]["inputPrefixSha256"] = digest.hexdigest()
            return result
        finally:
            runtime.close()
