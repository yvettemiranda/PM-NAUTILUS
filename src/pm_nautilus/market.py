"""Public Gamma discovery and market WS, feeding canonical Nautilus book events.

No credential import, private endpoint or signed client exists in this module.
"""

import asyncio
import json
import random
import re
import ssl
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime

import httpx
import msgspec
from websockets.asyncio.client import connect, process_exception
from websockets.exceptions import ConnectionClosed

from .config import SCALE, micros
from .books import Book
from .capture_feed import MarketCapture
from .rules import Token, Fees, SUPPORTED_CLOB_TICKS
from .market_availability import (
    market_assets,
    market_state,
    market_version,
    missing_orderbook,
    trading_eligible,
    verify_assets,
)
from .market_feed import MarketFeed
from .market_recovery import SnapshotRequests
from .store import observed_book_reader
from .service_freshness import STALE_SECONDS

GAMMA = "https://gamma-api.polymarket.com"
EVENTS_KEYSET = f"{GAMMA}/events/keyset"
WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
TAGS = f"{GAMMA}/tags/102982/related-tags/tags"
HEARTBEAT_SECONDS = 10
SUBSCRIPTION_SEND_TIMEOUT = 5
RECOVERY_SECONDS = 30
AVAILABILITY_RECHECK_SECONDS = 300
# Full public market discovery interval. Held positions never wait for it:
# their books stay subscribed and are processed on every quote.
DISCOVERY_SECONDS = 300
DISCOVERY_FRESHNESS_GRACE_SECONDS = 300
CLOB_BOOK = "https://clob.polymarket.com/book"
FRESH_BASELINE_RECOVERY_SECONDS = 30
DISCOVERY_PAGE_ATTEMPTS = 3
DISCOVERY_PAGE_SECONDS = 60
DISCOVERY_RETRY_AFTER_CAP_SECONDS = 5
DISCOVERY_RETRY_STATUSES = {429, 502, 503, 504}
# Use the same numeric conversion as Python's original JSON decoder.
_EVENTS_JSON = msgspec.json.Decoder(float_hook=float)
# Ordinary CLOB frames are at most list -> message -> levels -> level and
# express prices/quantities as strings. Restrict the fast path in C rather than
# traversing every decoded value in Python. Floats and deeper/extended JSON
# retain the original decoder, including its rounding and recursion limits.
_WS_JSON_VALUE = str | int | bool | None
_WS_JSON_SHAPE = _WS_JSON_VALUE
for _ in range(4):
    _WS_JSON_SHAPE = _WS_JSON_VALUE | list[_WS_JSON_SHAPE] | dict[str, _WS_JSON_SHAPE]
_WS_JSON = msgspec.json.Decoder(_WS_JSON_SHAPE, strict=True)


def _decode_market_frame(raw):
    if type(raw) in (str, bytes, bytearray):
        try:
            return _WS_JSON.decode(raw)
        except (msgspec.DecodeError, UnicodeError, RecursionError):
            pass
    return json.loads(raw)


def _book_ready_reader(runtime):
    observed_book = observed_book_reader(runtime)

    def ready(token_id):
        book = observed_book(token_id)
        return book is not None and book.ready

    return ready


def timestamp(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1_000_000_000)
    except (ValueError, OverflowError):
        return None


def array(value):
    result = json.loads(value, parse_float=Decimal) if isinstance(value, str) else value
    return result if isinstance(result, list) else []


def _named_augmented_market(market):
    if market.get("negRiskOther") is True:
        return False
    for key in ("groupItemTitle", "title", "question"):
        label = market.get(key)
        if not isinstance(label, str) or not any(c.isalnum() for c in label):
            continue
        label = label.strip().casefold()
        return label not in {"other", "tbd", "tba", "unnamed"} and not re.search(
            r"\bplaceholder\b|^unnamed\b|\bperson\s+[a-z]\b", label
        )
    return False


def _exact_units(value):
    # Fee terms and final payouts must fit the ledger without guessing or rounding.
    number = Decimal(str(value))
    if not number.is_finite() or not 0 <= number <= 1:
        raise ValueError("费率或兑付比例无效")
    result = micros(value)
    if Decimal(result) / SCALE != number:
        raise ValueError("费率或兑付比例精度超限")
    return result


def normalize(
    event,
    *,
    include_independent=False,
    include_augmented=False,
    include_v2=False,
    allow_legacy_ctf=False,
    counters=None,
):
    markets = event.get("markets") or []

    def count(reason, amount=1):
        if counters is not None and amount:
            counters[reason] = counters.get(reason, 0) + amount

    if any(
        event.get(k) is not v for k, v in (("active", True), ("closed", False), ("archived", False))
    ):
        count("EVENT_INACTIVE", len(markets))
        return []
    augmented = event.get("negRiskAugmented") is True
    if not markets or (augmented and not include_augmented):
        count("SCOPE", len(markets))
        return []
    neg_risk = event.get("negRisk") is True
    if augmented and not neg_risk:
        if event.get("negRisk") is False or event.get("enableNegRisk") is not True:
            count("SCOPE", len(markets))
            return []
        neg_risk = True
    independent = len(markets) > 1 and not neg_risk
    if independent and (not include_independent or event.get("enableNegRisk") is True):
        count("SCOPE", len(markets))
        return []
    n = len(markets) if neg_risk and len(markets) > 1 else 2
    out = []
    for m in markets:
        if not isinstance(m, dict):
            count("INVALID_METADATA")
            continue
        if (augmented and not _named_augmented_market(m)) or (
            (independent or augmented)
            and type(m.get("negRisk")) is bool
            and m["negRisk"] != neg_risk
        ):
            count("SCOPE")
            continue
        try:
            # A version on the parent event cannot identify an individual
            # market. Only archived, pre-migration CTF observations may omit it.
            if m.get("version") is None and (
                not allow_legacy_ctf or event.get("version") not in (None, "v1")
            ):
                raise ValueError("市场缺少协议版本")
            version = market_version(m)
        except ValueError:
            count("UNSUPPORTED_VERSION")
            continue
        if version == "v2" and not include_v2:
            count("V2_DISABLED")
            continue
        if not trading_eligible(m, version) or any(
            m.get(k) is not v
            for k, v in (
                ("active", True),
                ("closed", False),
                ("archived", False),
                ("acceptingOrders", True),
                ("enableOrderBook", True),
            )
        ):
            count("INACTIVE")
            continue
        reason = "INVALID_IDENTITY"
        try:
            condition = m.get("conditionId", "")
            if not re.fullmatch(r"0x[0-9a-fA-F]{64}", condition) or any(
                type(item.get("id")) not in (str, int) or not str(item["id"]).strip()
                for item in (event, m)
            ):
                count(reason)
                continue
            ids, outcomes = market_assets(m, version)
            reason = "INVALID_FEES"
            enabled = m.get("feesEnabled")
            schedule = m.get("feeSchedule") or {}
            fees = Fees(
                enabled,
                _exact_units(schedule["rate"]) if enabled else 0,
                schedule["exponent"] if enabled else 1,
            )
            reason = "INVALID_TIME"
            opened = timestamp(m.get("startDate")) or timestamp(event.get("startDate"))
            ends = timestamp(m.get("endDate")) or timestamp(event.get("endDate"))
            if opened is None or ends is None or ends <= opened:
                count(reason)
                continue
            reason = "UNSUPPORTED_TICK"
            tick = _exact_units(m["orderPriceMinTickSize"])
            if tick not in SUPPORTED_CLOB_TICKS:
                count(reason)
                continue
            reason = "INVALID_MINIMUM"
            minimum = micros(m["orderMinSize"])
            if minimum <= 0 or Decimal(minimum) / SCALE != Decimal(str(m["orderMinSize"])):
                count(reason)
                continue
            reason = "INVALID_METADATA"
            tags = {
                str(t["id"]): t.get("label") or t.get("slug") or str(t["id"])
                for t in (event.get("tags") or []) + (m.get("tags") or [])
                if t.get("id") is not None
            }
            pair = [
                Token(
                    tid,
                    str(event["id"]),
                    str(m["id"]),
                    condition,
                    outcome,
                    n,
                    neg_risk,
                    opened,
                    ends,
                    fees,
                    minimum,
                    tick,
                    event.get("title", ""),
                    m.get("question", ""),
                    event.get("slug", ""),
                    tuple(tags),
                    tuple(tags.values()),
                    timestamp(m.get("gameStartTime") or event.get("startTime")),
                    independent_market=independent,
                    augmented_neg_risk=augmented,
                    protocol_version=version,
                )
                for tid, outcome in zip(ids, outcomes, strict=True)
            ]
        except (ArithmeticError, AttributeError, KeyError, ValueError, TypeError):
            count(reason)
            continue  # Missing metadata never silently means fee-free/tradable.
        out.extend(pair)
        count("ACCEPTED_V2" if version == "v2" else "ACCEPTED_V1")
    return out


class UnverifiedResolution(ValueError):
    """The venue reports a final result but the identities or amounts cannot be proven."""


def resolution(raw, token, *, known_tokens=(), mode="TEST"):
    token.check_mode(mode)
    if str(raw.get("id")) != token.market_id or raw.get("conditionId") != token.condition_id:
        raise ValueError("结算 Market/Condition 身份不匹配")
    if market_version(raw) != token.protocol_version:
        raise ValueError("结算市场协议身份不匹配")
    v2 = token.protocol_version == "v2"
    status = str(raw.get("resolutionStatus" if v2 else "umaResolutionStatus", "")).lower()
    if v2 and raw.get("closed") is True and status not in ("inactive", "active", "resolved"):
        raise UnverifiedResolution("已关闭的 V2 市场缺少可识别的定案状态")
    if status not in (("resolved",) if v2 else ("resolved", "settled")):
        return None
    try:
        if raw.get("closed") is not True:
            raise ValueError("定案与关闭状态不符")
        ids = verify_assets(raw, token, known_tokens, legacy_payout=True)
        prices = [_exact_units(p) for p in array(raw.get("outcomePrices"))]
        if len(prices) != 2 or sum(prices) != SCALE:
            raise ValueError("结算比例无效")
        # Only the official, finalized pair can support fractional TEST payouts
        # (e.g. LFMP). Never infer them from a quote, a missing leg or a WS winner.
        if sorted(prices) not in ([0, SCALE], [SCALE // 2, SCALE // 2]) and (
            mode != "TEST" or "outcomes" not in raw
        ):
            raise ValueError("缺少可验证的按比例兑付依据")
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise UnverifiedResolution("定案资料不完整或与持仓不符") from exc
    return dict(zip(ids, prices, strict=True))


class MarketService:
    def __init__(self, runtime, transport=None, hub=None, *, capture=None):
        self.runtime = runtime
        self.hub = hub
        self.capture = (
            MarketCapture(runtime, capture)
            if capture is not None and getattr(runtime, "mode", None) == "TEST"
            else None
        )
        if self.capture is not None:
            runtime.capture_observer = self.capture
        self.http = (
            hub.http if hub is not None else httpx.AsyncClient(timeout=30, transport=transport)
        )
        self.tasks = {}
        self.streams = {}
        self.feed = MarketFeed()
        self.active_groups = {}
        self.sockets = {}
        self._ws_ssl_context = None
        self._tick_versions = {}
        self._tick_at = runtime.store.get("unsupported_tick_timestamps", {})
        self._availability_next_check = {}
        self._availability_fresh_pending = set()
        self._availability_subscribe_pending = set()
        self._availability_fresh_requested_at = {}
        self._availability_timestamp_floor = {}
        self.scan_status = runtime.store.get("scan", {})
        self.discovery_status = {
            "enabled": True,
            "monitoringSince": None,
            "lastAttemptAt": None,
            "lastSuccessAt": None,
            "error": None,
            "consecutiveFailures": 0,
            "failureSince": None,
            "affectedMarketCount": 0,
            "checkedMarketCount": 0,
        }
        self.categories = runtime.store.get("categories", [])
        self.closed = False
        self.loop_task = None
        self.scan_task = None
        self._scan_finished_at = None
        self.on_resolution = None
        self.resolution_task = None
        self.subscription_lock = asyncio.Lock()
        self.unsupported_ticks = runtime.store.get("unsupported_ticks", {})
        if hub is not None:
            hub.services.add(self)
            hub.unsupported_ticks.update(self.unsupported_ticks)
            for tid, at in self._tick_at.items():
                hub._tick_at[tid] = max(at, hub._tick_at.get(tid, 0))

    def capture_control(self, *, refresh=False):
        if self.capture is not None:
            self.capture.observe("sync", refresh)

    def stream_state(self, group, state, error=None):
        entry = self.streams.setdefault(group, {})
        entry.update(state=state, error=error)
        errors = [v["error"] for v in self.streams.values() if v.get("error")]
        current = errors[-1] if errors else None
        if self.scan_status.get("streamError") != current:
            self.scan_status["streamError"] = current
            self.runtime.store.put("scan", self.scan_status)

    def stream_diagnostics(self):
        if self.hub is not None:
            return self.hub.diagnostics_for(self)
        groups = []
        book_ready = _book_ready_reader(self.runtime)
        for group in sorted(self.streams):
            entry = self.streams[group]
            task = self.tasks.get(group)
            ids = self.subscription_ids(group)
            missing = [tid for tid in ids if not book_ready(tid)]
            groups.append(
                dict(
                    entry,
                    tokenCount=len(ids),
                    readyBookCount=len(ids) - len(missing),
                    missingTokenIds=missing,
                    taskRunning=task is not None and not task.done(),
                )
            )
        return self.feed.diagnostics(groups)

    def remember_error(self, key, exc):
        name = type(exc).__name__
        detail = f"{name}: {str(exc)[:180]}".rstrip(": ")
        suffix = key[0].upper() + key[1:]
        self.scan_status[key] = name
        self.scan_status[f"last{suffix}"] = detail
        self.scan_status[f"last{suffix}At"] = datetime.now(timezone.utc).isoformat()
        self.runtime.store.put("scan", self.scan_status)

    def start(self):
        # An explicit START acknowledges a latched fatal background error. Historical
        # details stay available so an automatic safety pause is never unexplained.
        self.runtime.start()
        self.acknowledge_service_error()

    async def start_async(self):
        await self.runtime.start_async()
        self.acknowledge_service_error()

    def acknowledge_service_error(self):
        if self.scan_status.pop("serviceError", None) is not None:
            self.scan_status["serviceErrorClearedAt"] = datetime.now(timezone.utc).isoformat()
            self.runtime.store.put("scan", self.scan_status)

    async def get(self, url, **params):
        response = await self.http.get(url, params=params)
        response.raise_for_status()
        if url == EVENTS_KEYSET:
            # Discovery pages can be several MiB after decompression. Decode
            # ordinary UTF-8 JSON directly from bytes and retain the original
            # decoder for encodings and values it accepts more broadly.
            try:
                return _EVENTS_JSON.decode(response.content)
            except (msgspec.DecodeError, UnicodeDecodeError):
                pass
        return response.json()

    async def discovery_page(self, **params):
        """Retry only this idempotent public page; never replay private requests."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DISCOVERY_PAGE_SECONDS
        for attempt in range(DISCOVERY_PAGE_ATTEMPTS):
            if self.closed:
                raise asyncio.CancelledError
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise httpx.ReadTimeout("公开 Event 分页重试时间用尽")
            try:
                # The client's usual timeout still applies to each attempt. This
                # extra deadline also bounds the sum of requests and backoffs.
                async with asyncio.timeout(remaining):
                    return await self.get(EVENTS_KEYSET, **params)
            except TimeoutError as exc:
                raise httpx.ReadTimeout("公开 Event 分页重试时间用尽") from exc
            except (httpx.TimeoutException, httpx.HTTPStatusError) as exc:
                response = exc.response if isinstance(exc, httpx.HTTPStatusError) else None
                if response is not None and response.status_code not in DISCOVERY_RETRY_STATUSES:
                    raise
                if attempt + 1 == DISCOVERY_PAGE_ATTEMPTS:
                    raise
                delay = 0.5 * 2**attempt
                if response is not None:
                    value = response.headers.get("Retry-After", "")
                    try:
                        retry_after = float(value)
                    except ValueError:
                        try:
                            retry_after = (
                                parsedate_to_datetime(value) - datetime.now(timezone.utc)
                            ).total_seconds()
                        except (ValueError, TypeError, OverflowError):
                            retry_after = 0
                    delay = max(
                        delay,
                        min(max(0, retry_after), DISCOVERY_RETRY_AFTER_CAP_SECONDS),
                    )
                delay += random.uniform(0, 0.25)
                if delay >= deadline - loop.time():
                    raise
                # Cancellation propagates through both the request and backoff;
                # closing a consumer must not start another page attempt.
                await asyncio.sleep(delay)

    @property
    def storage_available(self):
        return getattr(self.runtime, "storage_can_open", True)

    async def categories_refresh(self):
        if not self.storage_available:
            return
        tags = await self.get(TAGS, status="active", omit_empty="true")
        if not self.storage_available:
            return
        if not isinstance(tags, list) or not all(isinstance(tag, dict) for tag in tags):
            raise ValueError("首页栏目响应格式变化")
        tags = [t for t in tags if t.get("slug") not in {"all", "perps", "art"}]
        for slug in ("esports", "art"):
            tag = await self.get(f"{GAMMA}/tags/slug/{slug}", include_template="false")
            if not self.storage_available:
                return
            if not isinstance(tag, dict):
                raise ValueError("首页栏目标签响应格式变化")
            if not any(str(t.get("id")) == str(tag.get("id")) for t in tags):
                if slug == "esports":
                    idx = next(
                        (i + 1 for i, t in enumerate(tags) if t.get("slug") == "crypto"), len(tags)
                    )
                    tags.insert(idx, tag)
                else:
                    tags.append(tag)
        self.categories = [{"id": str(t["id"]), "label": t.get("label") or t["slug"]} for t in tags]
        if self.storage_available:
            self.runtime.store.put("categories", self.categories)

    def market_scope(self):
        preferences = getattr(self.runtime, "preferences", None)
        return (
            getattr(preferences, "includeIndependentMultiMarkets", False),
            getattr(preferences, "includeAugmentedNegRisk", False),
        )

    async def scan(self):
        if self.closed:
            return
        if not self.storage_available:
            self.scan_status.update(scanning=False, storageDeferred=True)
            self.discovery_status["storageDeferred"] = True
            return
        self.scan_status.pop("storageDeferred", None)
        if self.hub is not None:
            self.scan_status.update(scanning=True, lastError=None)
            try:
                await self.hub.discover(self)
            finally:
                self.scan_status["scanning"] = False
                if not self.closed and self.storage_available:
                    self.runtime.store.put("scan", self.scan_status)
            return
        r = self.runtime
        include_independent, include_augmented = self.market_scope()
        generation = getattr(r.store, "generation", None)
        started_at = datetime.now(timezone.utc).isoformat()
        status = self.discovery_status
        status.update(lastAttemptAt=started_at, checkedMarketCount=0)
        if status["monitoringSince"] is None:
            status["monitoringSince"] = started_at
        status.pop("storageDeferred", None)
        self.scan_status.update(scanning=True, lastError=None)
        tokens = {}
        seen = set()
        checked_markets = set()
        counters = {}
        scan_versions = self._tick_versions.copy()
        after_cursor = None
        cursors = set()
        try:
            try:
                await self.categories_refresh()
                self.scan_status.pop("categoryError", None)
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                self.scan_status["categoryError"] = type(exc).__name__
            while not self.closed:
                if getattr(r.store, "generation", None) != generation:
                    return
                if not self.storage_available:
                    self.scan_status["storageDeferred"] = True
                    status["storageDeferred"] = True
                    return
                params = {
                    "active": "true",
                    "closed": "false",
                    "limit": 100,
                    "order": "id",
                    "ascending": "true",
                }
                if after_cursor:
                    params["after_cursor"] = after_cursor
                payload = await self.discovery_page(**params)
                if self.closed or getattr(r.store, "generation", None) != generation:
                    return
                if not isinstance(payload, dict):
                    raise ValueError("公开 Event keyset 分页格式变化")
                page = payload.get("events")
                if not isinstance(page, list):
                    raise ValueError("公开 Event 分页格式变化")
                if not page:
                    break
                new = {str(e["id"]) for e in page} - seen
                if not new:
                    raise ValueError("公开 Event 分页没有前进")
                seen.update(new)
                for event in page:
                    for t in normalize(
                        event,
                        include_independent=include_independent,
                        include_augmented=include_augmented,
                        include_v2=getattr(r, "mode", None) == "TEST",
                        counters=counters,
                    ):
                        # normalize accepts only SDK-supported ticks.
                        previous = r.tokens.get(t.token_id)
                        t.check_update(previous)
                        t.check_update(tokens.get(t.token_id))
                        tokens[t.token_id] = previous if previous == t else t
                    checked_markets.update(
                        str(m["id"])
                        for m in event.get("markets") or []
                        if isinstance(m, dict) and m.get("id") is not None
                    )
                status["checkedMarketCount"] = len(checked_markets)
                self.scan_status["eventCountScanned"] = len(seen)
                cursor = payload.get("next_cursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or not cursor or cursor in cursors:
                    raise ValueError("公开 Event keyset 游标没有前进")
                cursors.add(cursor)
                after_cursor = cursor
            if self.closed or getattr(r.store, "generation", None) != generation:
                return
            if not self.storage_available:
                if not self.closed:
                    self.scan_status["storageDeferred"] = True
                    status["storageDeferred"] = True
                return
            # Commit discovery only after all pages succeed. Missing old tokens remain
            # available for held-position identity, but cannot open new cycles.
            await self._confirm_supported_ticks(tokens, scan_versions, generation)
            if (
                self.closed
                or not self.storage_available
                or getattr(r.store, "generation", None) != generation
            ):
                return
            for tid, version in self._tick_versions.items():
                if version != scan_versions.get(tid, 0) and tid in tokens and tid in r.tokens:
                    tokens[tid] = replace(tokens[tid], tick=r.tokens[tid].tick)
            for tid in self.unsupported_ticks:
                tokens.pop(tid, None)
            merged = [replace(t, open=False) for tid, t in r.tokens.items() if tid not in tokens]
            r.add_tokens(merged + list(tokens.values()), [t["id"] for t in self.categories])
            self.scan_status["discoveryCounts"] = dict(counters)
            self.scan_status["lastScanAt"] = datetime.now(timezone.utc).isoformat()
            status.update(
                lastSuccessAt=self.scan_status["lastScanAt"],
                error=None,
                consecutiveFailures=0,
                failureSince=None,
            )
            self.capture_control(refresh=True)
            r.drain()
            await self.sync_subscriptions()
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            if not self.closed and getattr(r.store, "generation", None) == generation:
                self.scan_status["lastError"] = f"{type(exc).__name__}: {str(exc)[:180]}"
                status.update(
                    error=type(exc).__name__,
                    consecutiveFailures=status["consecutiveFailures"] + 1,
                    failureSince=status["failureSince"] or started_at,
                )
        finally:
            self.scan_status["scanning"] = False
            if (
                not self.closed
                and getattr(r.store, "generation", None) == generation
                and self.storage_available
            ):
                r.store.put("scan", self.scan_status)

    async def sync_subscriptions(self):
        if self.hub is not None:
            await self.hub.sync_subscriptions()
            return
        async with self.subscription_lock:
            await self._sync_subscriptions()

    def recovering_ids(self):
        recovering = getattr(self.runtime, "market_recovering", None)
        if recovering is None:
            recovering = self.runtime.market_recovering = set()
        return recovering

    def _tick_services(self):
        return (self,)

    def _save_tick_quarantine(self):
        store = self.runtime.store
        with getattr(store, "transaction", nullcontext)():
            store.put("unsupported_ticks", self.unsupported_ticks)
            store.put(
                "unsupported_tick_timestamps",
                {tid: self._tick_at[tid] for tid in self.unsupported_ticks if tid in self._tick_at},
            )

    async def _confirm_supported_ticks(self, tokens, scan_versions, generation):
        # Gamma may lag a venue control event even on the next complete scan.
        # Only quarantine recovery or a conflict with an observed grid needs CLOB.
        services = self._tick_services()
        check_ids = set().union(*(service.unsupported_ticks for service in services))
        for tid in scan_versions:
            proposed = tokens.get(tid)
            previous = self.runtime.tokens.get(tid)
            if proposed and previous and proposed.tick != previous.tick:
                check_ids.add(tid)
        proposals = []
        for tid in check_ids:
            token = tokens.get(tid)
            if (
                not token
                or not token.open
                or self._tick_versions.get(tid) != scan_versions.get(tid)
            ):
                continue
            proposals.append(token)
            previous = self.runtime.tokens.get(tid)
            if previous and previous.tick != token.tick:
                tokens[tid] = replace(token, tick=previous.tick)
        if not proposals:
            return
        limit = asyncio.Semaphore(4)

        async def venue_timestamp(token):
            async with limit:
                try:
                    book = await self.get(CLOB_BOOK, token_id=token.token_id)
                    if (
                        book["asset_id"] == token.token_id
                        and book["market"] == token.condition_id
                        and micros(book["tick_size"]) == token.tick
                    ):
                        return int(book["timestamp"]) * 1_000_000
                except (httpx.HTTPError, TypeError, ValueError, KeyError):
                    pass
                return 0

        timestamps = await asyncio.gather(*(venue_timestamp(token) for token in proposals))
        if (
            self.closed
            or not self.storage_available
            or getattr(self.runtime.store, "generation", None) != generation
        ):
            return
        # Publish together after the final await. Intervening WS changes win.
        for token, at in zip(proposals, timestamps, strict=True):
            tid = token.token_id
            if self._tick_versions.get(tid) != scan_versions.get(tid) or at <= max(
                service._tick_at.get(tid, 0) for service in services
            ):
                continue
            tokens[tid] = token
            self.runtime.disconnect([tid])
            for service in services:
                if service.closed:
                    continue
                if tid in service.unsupported_ticks:
                    service.unsupported_ticks.pop(tid)
                    service._save_tick_quarantine()
                known = service.runtime.tokens.get(tid)
                if (
                    service is not self
                    and tid not in service.runtime.monitored
                    and tid in service.runtime.books
                ):
                    # Hub disconnect already covered subscribed consumers. An
                    # idle consumer can still retain a book until its next plan.
                    service.runtime.disconnect([tid])
                if service is self or known is not None:
                    service._tick_at[tid] = at
                    service._availability_timestamp_floor[tid] = max(
                        at, service._availability_timestamp_floor.get(tid, 0)
                    )
                    if service is not self and known.tick != token.tick:
                        service.runtime.add_tokens([replace(known, tick=token.tick)])

    def _reset_tick_book(self, tid, tick, ts):
        if tick in SUPPORTED_CLOB_TICKS:
            book = self.runtime.books.get(tid)
            self._availability_timestamp_floor[tid] = max(
                ts + 1 if ts else 0,
                book.timestamp if book else 0,
                self._availability_timestamp_floor.get(tid, 0),
            )
        else:
            # All quote frames are blocked for this token. It should not keep
            # every periodic TEST plan in baseline-recovery mode indefinitely.
            self._availability_timestamp_floor.pop(tid, None)
        self.runtime.disconnect([tid])

    def _snapshot_matches_tick(self, tid, bids, asks):
        if tid not in self._availability_timestamp_floor:
            return True
        tick = self.runtime.tokens[tid].tick
        return all(price % tick == 0 for levels in (bids, asks) for price, size in levels if size)

    def _new_tick(self, token, msg, ts):
        tick = micros(msg["new_tick_size"])
        if tick <= 0:
            raise ValueError("无效 tick 变更")
        tid = token.token_id
        previous_at = self._tick_at.get(tid, 0)
        if previous_at and (ts < previous_at or ts == previous_at and tick in SUPPORTED_CLOB_TICKS):
            return None
        if tid in self.unsupported_ticks and tick in SUPPORTED_CLOB_TICKS:
            # A late or unsequenced frame cannot release a quarantine. When
            # supplied, the old grid must agree with the held venue control.
            if (
                not previous_at
                or not ts
                or (
                    "old_tick_size" in msg
                    and micros(msg["old_tick_size"]) != self.unsupported_ticks[tid]
                )
            ):
                return None
        if ts:
            self._tick_at[tid] = ts
        if tick == token.tick and self.unsupported_ticks.get(tid, tick) == tick:
            return None
        self._tick_versions[tid] = self._tick_versions.get(tid, 0) + 1
        return tick

    def desired_subscription_ids(self):
        unavailable = getattr(self.runtime, "market_availability", {})
        return set(self.runtime.monitored) - unavailable.keys() - self.unsupported_ticks.keys()

    def availability_refresh_due(self, token):
        return asyncio.get_running_loop().time() >= self._availability_next_check.get(
            token.token_id, 0
        )

    def _availability_checked(self, token):
        self._availability_next_check[token.token_id] = (
            asyncio.get_running_loop().time() + AVAILABILITY_RECHECK_SECONDS
        )
        return datetime.now(timezone.utc)

    def availability_refresh_failed(self, token, code="metadata_unavailable"):
        now = self._availability_checked(token)
        entry = getattr(self.runtime, "market_availability", {}).get(token.token_id)
        if entry is not None:
            entry.update(
                checkedAt=now.isoformat(),
                nextCheckAt=(now + timedelta(seconds=AVAILABILITY_RECHECK_SECONDS)).isoformat(),
                lastError=code,
            )

    def known_market_tokens(self, token):
        registry = self.runtime.tokens
        condition_ids = getattr(registry, "condition_token_ids", None)
        candidates = (
            (registry[tid] for tid in condition_ids(token.condition_id))
            if condition_ids is not None
            else registry.values()
        )
        return [
            known
            for known in candidates
            if known.market_id == token.market_id and known.condition_id == token.condition_id
        ]

    async def observe_market_availability(self, raw, token):
        """A metadata response is observational; no ownership or settlement write."""
        if not self.availability_refresh_due(token):
            return
        peers = self.known_market_tokens(token)
        try:
            state = market_state(raw, token, peers)
        except (ValueError, TypeError, KeyError):
            self.availability_refresh_failed(token, "metadata_invalid")
            return
        # Venue trading flags apply to both outcomes, scoped strictly to this
        # Market/Condition pair. Another market in the Event is unaffected.
        ids = {known.token_id for known in peers}
        unavailable = getattr(self.runtime, "market_availability", None)
        if unavailable is None:
            unavailable = self.runtime.market_availability = {}
        generation = self.runtime.store.generation
        now = self._availability_checked(token)
        for known in peers:
            self._availability_checked(known)
        if state == "open":
            if any(tid in unavailable for tid in ids):
                # Invalidate every known outcome before clearing any order gate.
                # A shared consumer may retain a newer continuous source book.
                self.runtime.disconnect(ids)
                self.recovering_ids().update(ids)
                requested_at = asyncio.get_running_loop().time()
                for tid in ids:
                    book = self.runtime.books.get(tid)
                    self._availability_timestamp_floor[tid] = max(
                        self._availability_timestamp_floor.get(tid, 0),
                        book.timestamp if book is not None else 0,
                    )
                    self._availability_fresh_pending.add(tid)
                    self._availability_subscribe_pending.add(tid)
                    self._availability_fresh_requested_at[tid] = requested_at
                    unavailable.pop(tid, None)
                if self.capture is not None:
                    self.capture.observe("availability", ids, "recovering")
                self.runtime.dirty.add(self.runtime.cycle_id(token))
                await self.sync_subscriptions()
            return
        try:
            response = await self.http.get(CLOB_BOOK, params={"token_id": token.token_id})
        except httpx.HTTPError:
            for known in peers:
                self.availability_refresh_failed(known, "book_check_unavailable")
            return
        if (
            self.closed
            or self.runtime.store.generation != generation
            or self.runtime.tokens.get(token.token_id) != token
            or any(self.runtime.tokens.get(known.token_id) != known for known in peers)
        ):
            return
        if not missing_orderbook(response):
            for known in peers:
                entry = unavailable.get(known.token_id)
                if entry is not None:
                    entry.update(
                        checkedAt=now.isoformat(),
                        nextCheckAt=(
                            now + timedelta(seconds=AVAILABILITY_RECHECK_SECONDS)
                        ).isoformat(),
                        lastError="book_absence_unconfirmed",
                    )
            return
        for known in peers:
            tid = known.token_id
            previous = unavailable.get(tid)
            unavailable[tid] = {
                "status": "UNAVAILABLE",
                "reason": state,
                "marketId": token.market_id,
                "conditionId": token.condition_id,
                "tokenId": tid,
                "since": previous["since"] if previous is not None else now.isoformat(),
                "checkedAt": now.isoformat(),
                "nextCheckAt": (now + timedelta(seconds=AVAILABILITY_RECHECK_SECONDS)).isoformat(),
                "lastError": None,
            }
        self.runtime.disconnect(ids)
        if self.capture is not None:
            self.capture.observe("availability", ids, "unavailable")
        self.recovering_ids().difference_update(ids)
        self._availability_fresh_pending.difference_update(ids)
        self._availability_subscribe_pending.difference_update(ids)
        for tid in ids:
            self._availability_fresh_requested_at.pop(tid, None)
            self._availability_timestamp_floor.pop(tid, None)
        self.runtime.dirty.add(self.runtime.cycle_id(token))
        await self.sync_subscriptions()

    def refresh_stream_readiness(self, group):
        entry = self.streams.get(group)
        # Runs before every received frame. READY only ever moves to READY
        # here, so re-checking every member and re-publishing the same state
        # (which makes the shared hub recompute every consumer's stream
        # errors) cannot change anything.
        if entry is not None and entry.get("state") == "AWAITING_BOOKS":
            if all(self.runtime.books[tid].ready for tid in self.subscription_members(group)):
                self.stream_state(group, "READY")

    async def _sync_subscriptions(self):
        if self.closed:
            return
        # Stable socket slots allow one unavailable market to unsubscribe without
        # invalidating healthy sibling streams or removing held identities.
        monitored = self.desired_subscription_ids()
        for group in list(self.tasks):
            active = self.active_groups.setdefault(group, set(group))
            removed = active - monitored
            active.intersection_update(monitored)
            # Preserve legacy filter compaction and tuple diagnostics. A proven
            # unavailable held token is the special case requiring in-place
            # removal so its healthy peers retain uninterrupted books.
            unavailable = getattr(self.runtime, "market_availability", {})
            if removed and not (removed & (unavailable.keys() | self.unsupported_ticks.keys())):
                task = self.tasks.pop(group)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.active_groups.pop(group, None)
                self.streams.pop(group, None)
                continue
            if removed:
                self.runtime.disconnect(removed)
                ws = self.sockets.get(group)
                if ws is not None:
                    try:
                        await ws.send(
                            json.dumps({"operation": "unsubscribe", "assets_ids": sorted(removed)})
                        )
                    except Exception:
                        pass  # Socket heartbeat owns transport recovery.
            if not active:
                task = self.tasks.pop(group)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.active_groups.pop(group, None)
                self.streams.pop(group, None)
            else:
                self.refresh_stream_readiness(group)
        # Reopened outcomes rejoin existing slots in place, even when an
        # unheld counteroutcome becomes eligible one control tick later.
        assigned = set().union(*self.active_groups.values()) if self.active_groups else set()
        recovering_additions = sorted((monitored - assigned) & self._availability_fresh_pending)
        for group, active in self.active_groups.items():
            added = recovering_additions[: 200 - len(active)]
            if not added:
                continue
            del recovering_additions[: len(added)]
            active.update(added)
            self.runtime.disconnect(added)
            ws = self.sockets.get(group)
            if ws is not None:
                try:
                    await ws.send(json.dumps({"operation": "subscribe", "assets_ids": added}))
                    self._availability_subscribe_pending.difference_update(added)
                except Exception:
                    pass
            self.stream_state(group, "AWAITING_BOOKS", self.streams.get(group, {}).get("error"))
        # Compact only excess fragments, keeping complete groups undisturbed.
        assigned = set().union(*self.active_groups.values()) if self.active_groups else set()
        new_groups = (len(monitored - assigned) + 199) // 200
        if len(self.tasks) + new_groups > (len(monitored) + 199) // 200 + 1:
            for group in list(self.tasks):
                if len(self.active_groups[group]) < 200:
                    self.runtime.disconnect(self.active_groups[group])
                    task = self.tasks.pop(group)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    self.active_groups.pop(group, None)
                    self.streams.pop(group, None)
        assigned = set().union(*self.active_groups.values()) if self.active_groups else set()
        additions = sorted(monitored - assigned)
        for i in range(0, len(additions), 200):
            group = tuple(additions[i : i + 200])
            self.active_groups[group] = set(group)
            self.tasks[group] = asyncio.create_task(self.socket(group))
        self.runtime.release_unmonitored()
        errors = [v["error"] for v in self.streams.values() if v.get("error")]
        current = errors[-1] if errors else None
        if self.scan_status.get("streamError") != current:
            self.scan_status["streamError"] = current
            self.runtime.store.put("scan", self.scan_status)

    def _notice(self, msg, allowed):
        # A lifecycle notification is only a wake-up hint. Never import tokens,
        # close books or credit an outcome from a WebSocket announcement.
        condition = msg.get("condition_id") or msg.get("market")
        if not isinstance(condition, str) or not condition:
            return
        kind = msg["event_type"]
        if kind == "new_market":
            self.feed.hint(kind)
            return
        ids = {
            tid
            for tid in allowed
            if (token := self.runtime.tokens.get(tid)) and token.condition_id == condition
        }
        if not ids or not self.feed.hint(kind):
            return
        for service in self._tick_services():
            if not service.on_resolution or not ids.intersection(service.runtime.monitored):
                continue
            if service.resolution_task is None or service.resolution_task.done():
                service.resolution_task = asyncio.create_task(service.run_resolution())
                self.feed.counts["hintChecks"] += 1

    def message(self, msg, allowed, *, _prepared=None):
        if self.closed:
            return
        r = self.runtime
        # Optional TEST decoding is only a message-local value source. LIVE
        # always uses the original raw parser and the same processing below.
        if _prepared is not None and (
            getattr(r, "mode", None) != "TEST" or _prepared.raw is not msg
        ):
            _prepared = None
        allowed = set(allowed) - getattr(r, "market_availability", {}).keys()
        kind = msg.get("event_type")
        if kind in ("new_market", "market_resolved"):
            return self._notice(msg, allowed)
        if self.unsupported_ticks and kind != "tick_size_change":
            allowed.difference_update(self.unsupported_ticks)
        ts = int(msg.get("timestamp", 0)) * 1_000_000
        if kind == "price_change":
            resync = None
            if self.hub is None:
                msg, resync = self.feed.changes(r, allowed, msg)
                if _prepared is not None and _prepared.raw is not msg:
                    _prepared = None
            affected = [] if self.capture is not None and self.capture.recording() else None
            for index, change in enumerate(msg.get("price_changes", [])):
                tid = change.get("asset_id")
                if tid not in allowed or msg.get("market") != r.tokens[tid].condition_id:
                    continue
                b = r.books[tid]
                shadow = r.shadow_depth(b)
                side = (
                    "BID"
                    if change.get("side") == "BUY"
                    else "ASK"
                    if change.get("side") == "SELL"
                    else None
                )
                levels = (
                    _prepared.change_level(index)
                    if _prepared is not None
                    else [(micros(change["price"]), micros(change["size"]))]
                )
                at = max(ts, b.timestamp) if change.get("epoch") else ts
                if side and b.delta(side, levels, at):
                    r.checkpoint_shadow(tid, shadow)
                    r.native.feed_delta(r.tokens[tid], b, side, levels)
                    r.dirty.add(r.cycle_id(r.tokens[tid]))
                    if affected is not None:
                        affected.append((tid, change["side"], levels))
            if affected is not None:
                # Capture a whole exchange frame before strategy evaluation.
                self.capture.observe("deltas", affected, ts // 1_000_000)
            r.drain()
            return resync
        elif kind == "book":
            tid = msg.get("asset_id")
            if tid in allowed and msg.get("market") == r.tokens[tid].condition_id:
                if ts < self._availability_timestamp_floor.get(tid, 0):
                    return

                def levels(side):
                    if _prepared is not None:
                        return _prepared.book_levels(side)
                    return [(micros(x["price"]), micros(x["size"])) for x in msg[side]]

                bids, asks = levels("bids"), levels("asks")
                if not self._snapshot_matches_tick(tid, bids, asks):
                    return
                if self.hub is None:
                    checked = self.feed.snapshot(r, tid, msg, ts)
                    if not isinstance(checked, dict):
                        return checked
                    if checked is not msg:
                        ts = int(checked["timestamp"]) * 1_000_000
                before_revision = r.books[tid].revision
                r.book(tid, bids, asks, ts)
                if r.books[tid].ready and r.books[tid].revision != before_revision:
                    was_recovering = tid in self._availability_fresh_pending
                    self._availability_fresh_pending.discard(tid)
                    self._availability_subscribe_pending.discard(tid)
                    self._availability_fresh_requested_at.pop(tid, None)
                    self._availability_timestamp_floor.pop(tid, None)
                    self.recovering_ids().discard(tid)
                    if was_recovering:
                        if self.capture is not None:
                            self.capture.observe("availability", {tid}, "ready")
                        r.dirty.add(r.cycle_id(r.tokens[tid]))
                        r.drain()
        elif kind == "tick_size_change":
            tid = msg.get("asset_id")
            if tid in allowed and msg.get("market") == r.tokens[tid].condition_id:
                tick = self._new_tick(r.tokens[tid], msg, ts)
                if tick is None:
                    return
                t = replace(r.tokens[tid], tick=tick)
                if self.capture is not None:
                    self.capture.observe("tick", tid, t.tick)
                if t.tick not in SUPPORTED_CLOB_TICKS:
                    self.unsupported_ticks[tid] = t.tick
                    self._save_tick_quarantine()
                    t = replace(t, open=False)
                    exposed = any(
                        row["token_id"] == tid and row["quantity"] > 0
                        for row in r.business["cycles"].values()
                    ) or any(
                        row["token_id"] == tid for row in r.store.intents(active_only=True).values()
                    )
                    if exposed:
                        self.remember_error(
                            "serviceError", ValueError("持仓或在途订单的 tick 不受支持")
                        )
                        r.pause()
                elif tid in self.unsupported_ticks:
                    self.unsupported_ticks.pop(tid)
                    self._save_tick_quarantine()
                self._reset_tick_book(tid, tick, ts)
                r.add_tokens([t])
                return tid

    def subscription_ids(self, group):
        return tuple(sorted(self.active_groups.get(group, group)))

    def subscription_members(self, group):
        """The same IDs as subscription_ids, unsorted, for membership checks only.

        Callers must not mutate or retain it; anything sent to the venue keeps
        the sorted subscription_ids order.
        """
        return self.active_groups.get(group, group)

    def socket_opened(self, group, ws):
        self.sockets[group] = ws

    def socket_closed(self, group):
        self.sockets.pop(group, None)

    def baseline_consumers(self, group):
        return [self]

    def baseline_recovery_services(self):
        """Every service whose pending baseline requests could be due."""
        return (self,)

    def consumer_subscription_ids(self, service):
        return service.desired_subscription_ids()

    def baseline_recovery_due(self, now, members):
        """Cheap necessary condition for recover_consumer_baselines to act.

        A token is due only when it is still pending a fresh baseline and its
        request is at least FRESH_BASELINE_RECOVERY_SECONDS old. Checking that
        over a superset of the consumers avoids rebuilding every consumer's
        subscription set on each received frame when nothing can be due.
        """
        return any(
            tid in getattr(service, "_availability_fresh_pending", ())
            and now - requested_at >= FRESH_BASELINE_RECOVERY_SECONDS
            and tid in members
            for service in self.baseline_recovery_services()
            if not getattr(service, "closed", False)
            for tid, requested_at in getattr(
                service, "_availability_fresh_requested_at", {}
            ).items()
        )

    async def recover_consumer_baselines(self, group, ws):
        """Bounded escalation when an idempotent subscribe returned no snapshot.

        Only the affected token's baselines are invalidated. Other outcomes on
        this connection keep their continuous books, heartbeat and shadow depth.
        """
        if not self.baseline_recovery_due(
            asyncio.get_running_loop().time(), self.subscription_members(group)
        ):
            return
        async with self.subscription_lock:
            if self.closed or group not in self.streams:
                return
            now = asyncio.get_running_loop().time()
            consumers = self.baseline_consumers(group)
            # A pending direction may be outside this group or no longer
            # subscribed. Build a consumer's full subscription set only once.
            active = self.subscription_members(group)
            subscriptions = {}
            due = set()
            for service in consumers:
                if not service.closed:
                    ids = subscriptions[service] = self.consumer_subscription_ids(service)
                    due.update(
                        tid
                        for tid, requested_at in service._availability_fresh_requested_at.items()
                        if tid in active
                        and tid in service._availability_fresh_pending
                        and tid in ids
                        and now - requested_at >= FRESH_BASELINE_RECOVERY_SECONDS
                    )
            if not due:
                return
            # Invalidate before the first await, retaining consumed TEST depth.
            for tid in due:
                self._availability_timestamp_floor[tid] = max(
                    self._availability_timestamp_floor.get(tid, 0),
                    self.runtime.books[tid].timestamp,
                )
            self.runtime.disconnect(due)
            for service, subscribed in subscriptions.items():
                ids = due & subscribed
                for tid in ids:
                    service._availability_timestamp_floor[tid] = max(
                        service._availability_timestamp_floor.get(tid, 0),
                        service.runtime.books[tid].timestamp,
                        self._availability_timestamp_floor[tid],
                    )
                service._availability_fresh_pending.update(ids)
                service.recovering_ids().update(ids)
                if service.capture is not None:
                    service.capture.observe("availability", ids, "recovering")
                for tid in ids:
                    service._availability_fresh_requested_at[tid] = now
                    service._availability_subscribe_pending.discard(tid)
            async with asyncio.timeout(SUBSCRIPTION_SEND_TIMEOUT):
                await ws.send(json.dumps({"operation": "unsubscribe", "assets_ids": sorted(due)}))
                if self.closed or not due.issubset(self.subscription_members(group)):
                    return
                await ws.send(json.dumps({"operation": "subscribe", "assets_ids": sorted(due)}))
            entry = self.streams.get(group)
            if entry is not None:
                entry["snapshotRetries"] = entry.get("snapshotRetries", 0) + 1
                self.stream_state(group, "AWAITING_BOOKS", entry.get("error"))

    def socket_error(self, group, key, exc):
        self.remember_error(key, exc)

    def pause_socket(self, group, exc):
        self.runtime.pause()

    async def _request_snapshots(self, ws, group, requests, periodic):
        async with self.subscription_lock:
            if self.closed or group not in self.streams:
                return
            missing = {
                tid
                for tid in self.subscription_members(group)
                if tid not in self.unsupported_ticks and not self.runtime.books[tid].ready
            }
            ids, gaps, retries = requests.collect(
                asyncio.get_running_loop().time(), missing, periodic=periodic
            )
            if not ids:
                return
            # Bound time holding the hub-wide lock. On a blocked send the
            # socket owner invalidates this group and reopens the connection.
            async with asyncio.timeout(SUBSCRIPTION_SEND_TIMEOUT):
                for op in ("unsubscribe", "subscribe"):
                    await ws.send(json.dumps({"operation": op, "assets_ids": ids}))
            if gaps:
                self.feed.counts["resyncRequests"] += gaps
                self.feed.counts["resyncBatches"] += 1
                self.feed.counts["resyncRetries"] += retries
            if retries or len(ids) > gaps:
                entry = self.streams[group]
                entry["snapshotRetries"] = entry.get("snapshotRetries", 0) + 1

    async def _refresh_tick_subscription(self, ws, group, tid):
        # Tick changes are control messages. They still act immediately,
        # including unsubscribe-only for an unsupported price increment.
        async with self.subscription_lock:
            if tid in self.subscription_members(group):
                async with asyncio.timeout(SUBSCRIPTION_SEND_TIMEOUT):
                    await ws.send(json.dumps({"operation": "unsubscribe", "assets_ids": [tid]}))
                    if tid not in self.unsupported_ticks:
                        await ws.send(json.dumps({"operation": "subscribe", "assets_ids": [tid]}))

    async def receive(self, ws, group):
        """Keep processing quotes in order, even while individual assets resync."""
        loop = asyncio.get_running_loop()
        requests = SnapshotRequests()
        last_pong = next_ping = loop.time()
        next_recovery = next_ping + RECOVERY_SECONDS

        async def maintain():
            nonlocal next_ping, next_recovery
            now = loop.time()
            if now >= next_ping:
                if now - last_pong > RECOVERY_SECONDS:
                    self.feed.counts["textHeartbeatTimeouts"] += 1
                    raise ConnectionError("市场文本心跳PONG超时")
                async with asyncio.timeout(SUBSCRIPTION_SEND_TIMEOUT):
                    await ws.send("PING")
                self.streams[group]["lastPingAt"] = datetime.now(timezone.utc).isoformat()
                next_ping = loop.time() + HEARTBEAT_SECONDS
            periodic = now >= next_recovery
            if periodic or now >= requests.deadline:
                await self._request_snapshots(ws, group, requests, periodic)
                if periodic:
                    next_recovery = loop.time() + RECOVERY_SECONDS

        while not self.closed:
            await self.recover_consumer_baselines(group, ws)
            self.refresh_stream_readiness(group)
            await maintain()
            deadline = min(next_ping, next_recovery, requests.deadline)
            try:
                async with asyncio.timeout_at(deadline):
                    raw = await ws.recv()
            except TimeoutError:
                continue
            self.streams[group]["lastReceivedAt"] = datetime.now(timezone.utc).isoformat()
            if raw == "PONG":
                last_pong = loop.time()
                self.streams[group]["lastPongAt"] = datetime.now(timezone.utc).isoformat()
                continue
            if raw == "PING":
                async with asyncio.timeout(SUBSCRIPTION_SEND_TIMEOUT):
                    await ws.send("PONG")
                continue
            messages = _decode_market_frame(raw)
            del raw
            if not isinstance(messages, list):
                messages = [messages]
            for index in range(len(messages)):
                # Re-read membership after every yield. Don't retain a decoded
                # snapshot burst on an idle connection until the next frame.
                changed = self.message(messages[index], self.subscription_members(group))
                messages[index] = None
                if changed is not None:
                    entry = self.streams[group]
                    if entry["state"] != "AWAITING_BOOKS":
                        self.stream_state(group, "AWAITING_BOOKS", entry.get("error"))
                    if isinstance(changed, set):
                        requests.add(changed, loop.time())
                    else:
                        await self._refresh_tick_subscription(ws, group, changed)
                await asyncio.sleep(0)
                if index + 1 < len(messages) and loop.time() >= min(next_ping, requests.deadline):
                    await maintain()
            del messages
            self.refresh_stream_readiness(group)

    def _websocket_ssl_context(self):
        # Public connections share the same verified trust configuration for
        # this service lifetime, just as the public HTTP connection pool does.
        # Reconnects must not reload and retain a CA store for every socket.
        if self._ws_ssl_context is None:
            self._ws_ssl_context = ssl.create_default_context()
        return self._ws_ssl_context

    async def socket(self, group):
        r = self.runtime
        backoff = 1
        try:
            while not self.closed:
                r.disconnect(self.subscription_ids(group))
                connected_at = None
                previous_error = self.streams.get(group, {}).get("error")
                self.stream_state(group, "CONNECTING", previous_error)
                try:
                    async with connect(
                        WS,
                        ping_interval=10,
                        ping_timeout=10,
                        max_size=16 * 1024 * 1024,
                        ssl=self._websocket_ssl_context(),
                    ) as ws:
                        self.socket_opened(group, ws)
                        try:
                            async with asyncio.timeout(SUBSCRIPTION_SEND_TIMEOUT):
                                await ws.send(
                                    json.dumps(
                                        {
                                            "assets_ids": list(self.subscription_ids(group)),
                                            "type": "market",
                                            "custom_feature_enabled": True,
                                        }
                                    )
                                )
                            connected_at = asyncio.get_running_loop().time()
                            self.stream_state(group, "AWAITING_BOOKS", previous_error)
                            await self.receive(ws, group)
                        finally:
                            # Close handshakes may take seconds. Remove stale
                            # depth before __aexit__ can yield to another group.
                            self.socket_closed(group)
                            r.disconnect(self.subscription_ids(group))
                            if (
                                connected_at is not None
                                and asyncio.get_running_loop().time() - connected_at
                                >= RECOVERY_SECONDS
                            ):
                                backoff = 1
                except Exception as exc:
                    # Use the pinned client's handshake classification (including
                    # HTTP 500/502/503/504). Auth errors and unknown bugs stay fatal.
                    retryable = isinstance(exc, (ConnectionClosed, ConnectionError, ValueError))
                    retryable = retryable or process_exception(exc) is None
                    self.socket_error(group, "streamError", exc)
                    self.stream_state(group, "RECONNECTING", type(exc).__name__)
                    if not retryable:
                        self.socket_error(group, "serviceError", exc)
                        self.pause_socket(group, exc)
                if self.closed:
                    break
                # A successful handshake alone is not proof of recovery.
                # Spread simultaneous retries across groups after an outage.
                self.feed.counts["reconnects"] += 1
                await asyncio.sleep(random.uniform(backoff * 0.75, backoff))
                backoff = min(backoff * 2, 30)
        finally:
            self.socket_closed(group)
            r.disconnect(self.subscription_ids(group))
            if group in self.streams:
                self.stream_state(group, "STOPPED", self.streams[group].get("error"))

    async def run(self):
        while not self.closed:
            try:
                if self.scan_task is not None and self.scan_task.done():
                    completed, self.scan_task = self.scan_task, None
                    completed.result()
                if self.scan_task is None and (
                    self._scan_finished_at is None
                    or (self.hub or self).feed.scan_due()
                    or asyncio.get_running_loop().time() - self._scan_finished_at
                    >= DISCOVERY_SECONDS
                ):
                    # Public discovery may await hundreds of cursor pages. Keep
                    # control checks independent without overlapping scans or
                    # running more than one hint-triggered scan at a time.
                    self.scan_task = asyncio.create_task(self.run_scan())
                self.runtime.refresh_eligibility()
                self.capture_control(refresh=True)
                self.runtime.drain()
                if self._scan_finished_at is not None:
                    # Preserve startup ordering: do not subscribe persisted open
                    # discovery before the first full scan attempt has finished.
                    # Marked periodic: a shared TEST hub may serve it from a
                    # full plan made moments ago for another account.
                    self._periodic_sync = True
                    try:
                        await self.sync_subscriptions()
                    finally:
                        self._periodic_sync = False
                if self.on_resolution and (
                    self.resolution_task is None or self.resolution_task.done()
                ):
                    self.resolution_task = asyncio.create_task(self.run_resolution())
            except Exception as exc:
                # Keep the service observable and retryable, without silently
                # leaving a dead task behind a RUNNING UI.
                self.runtime.pause()
                self.remember_error("serviceError", exc)
            await asyncio.sleep(5)

    async def run_scan(self):
        try:
            if self.hub is None:
                self.feed.scan_started()
            await self.scan()
        except Exception as exc:
            if not self.closed:
                self.runtime.pause()
                self.remember_error("serviceError", exc)
        finally:
            self._scan_finished_at = asyncio.get_running_loop().time()
            if self.hub is None:
                self.feed.scan_finished()

    async def run_resolution(self):
        try:
            await self.on_resolution()
        except Exception as exc:
            if not self.closed:
                self.runtime.pause()
                self.remember_error("serviceError", exc)

    async def close(self):
        self.closed = True
        self.discovery_status["enabled"] = False
        if self.capture is not None:
            self.capture.observe("stop")
            if getattr(self.runtime, "capture_observer", None) is self.capture:
                del self.runtime.capture_observer
        tasks = (
            list(self.tasks.values())
            + ([self.loop_task] if self.loop_task else [])
            + ([self.scan_task] if self.scan_task else [])
            + ([self.resolution_task] if self.resolution_task else [])
        )
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        if self.hub is None:
            await self.http.aclose()
        else:
            self.hub.services.discard(self)
            await self.hub.sync_subscriptions()


# consumer_subscription_ids implementations equal to
# service.desired_subscription_ids(), apart from error handling.
ORIGINAL_CONSUMER_ID_RULES = {MarketService.consumer_subscription_ids}


class _PublicStore:
    """Transient public diagnostics; never a trading ledger or wallet."""

    def __init__(self):
        self.values = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def put(self, key, value):
        self.values[key] = value


class _PublicRuntime:
    # The shared, public-only catalog supplies TEST accounts. Consumers must
    # independently pass the mode check before receiving any V2 identities.
    mode = "TEST"

    def __init__(self, hub):
        self.hub = hub
        self.store = _PublicStore()
        self.tokens = {}
        self.books = defaultdict(Book)
        self.monitored = set()

    def add_tokens(self, tokens, official_tags=None):
        changed_ticks = set()
        for token in tokens:
            tid = token.token_id
            previous = self.tokens.get(tid)
            token.check_update(previous)
            scan_versions = self.hub._scan_tick_versions
            if (
                previous is not None
                and scan_versions is not None
                and self.hub._tick_versions.get(tid, 0) != scan_versions.get(tid, 0)
            ):
                # A page collected before a WS control event cannot roll that
                # event back when the complete discovery is finally committed.
                token = replace(token, tick=previous.tick)
            # Consumers already retain equal immutable Tokens. Keep the source
            # on that same object after resolving any in-flight WS tick change.
            if previous == token:
                continue
            if previous is not None and previous.tick != token.tick:
                changed_ticks.add(tid)
            self.tokens[tid] = token
        if changed_ticks:
            # Metadata can reach Gamma before the socket's tick notification.
            # Existing prices are not a baseline for the newly discovered tick.
            self.disconnect(changed_ticks)

    def drain(self):
        pass

    def disconnect(self, token_ids):
        ids = set(token_ids)
        for tid in ids:
            if tid in self.books:
                self.books[tid].disconnect()
        for service in tuple(self.hub.services):
            if not service.closed:
                try:
                    service.runtime.disconnect(ids & service.runtime.monitored)
                except Exception as exc:
                    self.hub.consumer_error(service, exc)

    def release_unmonitored(self):
        for tid in self.books.keys() - self.monitored:
            del self.books[tid]
        # Runs on every full plan: collect stale IDs without copying the catalog.
        stale = [
            tid
            for tid, token in self.tokens.items()
            if not token.open and tid not in self.monitored
        ]
        for tid in stale:
            del self.tokens[tid]

    def pause(self):
        for service in tuple(self.hub.services):
            self.hub.consumer_error(service, RuntimeError("公开行情源发生不可恢复错误"))


class PublicMarketHub(MarketService):
    """One public discovery/WS source, with completely separate consumers."""

    def __init__(self, transport=None):
        self.services = set()
        self.active_groups = {}
        self.sockets = {}
        self.discovery_lock = asyncio.Lock()
        self.discovered_at = None
        self.discovery_version = 0
        self.consumer_versions = {}
        self.consumer_market_scopes = {}
        self._published_market_scope = (False, False)
        self._tick_versions = {}
        self._scan_tick_versions = None
        self._next_group = 0
        self._subscription_monitored = {}
        super().__init__(_PublicRuntime(self), transport=transport)
        # TEST diagnostics allow a bounded round after the scheduled interval.
        # The app's LIVE projection ignores this hint on the shared source.
        # Repeated attempts never move the deadline from its last-success base.
        self.discovery_status["staleAfterSeconds"] = max(
            STALE_SECONDS, DISCOVERY_SECONDS + DISCOVERY_FRESHNESS_GRACE_SECONDS
        )

    def consumer_error(self, service, exc):
        if service.closed:
            return
        # A consumer's native/SQLite failure must never stop another consumer's
        # public feed. Each consumer still records its own fatal safety pause.
        try:
            service.runtime.pause()
        except Exception:
            pass
        try:
            service.remember_error("serviceError", exc)
        except Exception:
            pass

    @property
    def storage_available(self):
        # Discovery is shared, but each consumer commits only to its own ledger.
        return any(not s.closed and s.storage_available for s in self.services)

    def _tick_services(self):
        return (self, *(service for service in self.services if not service.closed))

    def market_scope(self):
        scopes = [s.market_scope() for s in self.services if not s.closed and s.storage_available]
        return any(scope[0] for scope in scopes), any(scope[1] for scope in scopes)

    async def discover(self, requester):
        async with self.discovery_lock:
            if self.closed or requester.closed or not requester.storage_available:
                return
            now = asyncio.get_running_loop().time()
            scope = self.market_scope()
            needs_expansion = any(
                requested and not published
                for requested, published in zip(scope, self._published_market_scope, strict=True)
            )
            if (
                self.discovered_at is None
                or now - self.discovered_at >= DISCOVERY_SECONDS
                or needs_expansion
                or self.feed.scan_due()
            ):
                self._scan_tick_versions = dict(self._tick_versions)
                self.feed.scan_started()
                try:
                    await super().scan()
                finally:
                    self._scan_tick_versions = None
                    self.feed.scan_finished()
                if self.scan_status.get("lastError") is None and not self.scan_status.get(
                    "storageDeferred"
                ):
                    self.discovery_version += 1
                    self.discovered_at = asyncio.get_running_loop().time()
                    self._published_market_scope = scope
                for service in tuple(self.services):
                    self.apply_discovery(service)
            else:
                self.apply_discovery(requester)
            await self.sync_subscriptions()

    def apply_discovery(self, service):
        if service.closed:
            return
        service.discovery_status = dict(self.discovery_status)
        if not service.storage_available:
            service.scan_status["storageDeferred"] = True
            return
        service.scan_status.pop("storageDeferred", None)
        include_v2 = getattr(service.runtime, "mode", None) == "TEST"
        try:
            # Discovery belongs to the shared source. Fatal acknowledgements and
            # stream health belong to each mode and must not be replayed by a scan.
            for key in (
                "scanning",
                "lastError",
                "eventCountScanned",
                "discoveryCounts",
                "lastScanAt",
                "categoryError",
            ):
                if key in self.scan_status:
                    service.scan_status[key] = self.scan_status[key]
            if not include_v2 and "discoveryCounts" in self.scan_status:
                counts = dict(self.scan_status["discoveryCounts"])
                if "ACCEPTED_V2" in counts:
                    counts["V2_DISABLED"] = counts.get("V2_DISABLED", 0) + counts.pop("ACCEPTED_V2")
                service.scan_status["discoveryCounts"] = counts
            service.categories = [dict(category) for category in self.categories]
            if self.scan_status.get("categoryError") is None:
                service.scan_status.pop("categoryError", None)
            version = self.consumer_versions.get(service)
            scope = service.market_scope()
            if (
                self.discovery_version
                and (
                    version != self.discovery_version
                    or scope != self.consumer_market_scopes.get(service, (False, False))
                )
                and self.scan_status.get("lastError") is None
            ):
                include_independent, include_augmented = scope
                tokens = {
                    tid: token
                    for tid, token in self.runtime.tokens.items()
                    if token.open
                    and (include_v2 or token.protocol_version == "v1")
                    and token.tick in SUPPORTED_CLOB_TICKS
                    and tid not in service.unsupported_ticks
                    and (include_independent or not token.independent_market)
                    and (include_augmented or not token.augmented_neg_risk)
                }
                closed = [
                    replace(t, open=False)
                    for tid, t in service.runtime.tokens.items()
                    if tid not in tokens
                ]
                service.runtime.add_tokens(
                    closed + list(tokens.values()), [t["id"] for t in self.categories]
                )
                service.runtime.store.put("categories", service.categories)
                service.capture_control(refresh=True)
                service.runtime.drain()
                self.consumer_versions[service] = self.discovery_version
                self.consumer_market_scopes[service] = scope
            service.runtime.store.put("scan", service.scan_status)
        except Exception as exc:
            self.consumer_error(service, exc)

    def subscription_ids(self, group):
        return tuple(sorted(self.active_groups.get(group, ())))

    def subscription_members(self, group):
        return self.active_groups.get(group, ())

    def baseline_recovery_services(self):
        # baseline_consumers(group) is always a subset of these services.
        return tuple(self.services)

    def socket_opened(self, group, ws):
        self.sockets[group] = ws

    def socket_closed(self, group):
        self.sockets.pop(group, None)

    def socket_consumers(self, group):
        ids = self.active_groups.get(group, set())
        return [
            service
            for service in tuple(self.services)
            if not service.closed and ids & self.consumer_subscription_ids(service)
        ]

    def baseline_consumers(self, group):
        return self.socket_consumers(group)

    def socket_error(self, group, key, exc):
        # Keep source history, but a socket fault only affects its subscribers.
        MarketService.remember_error(self, key, exc)
        for service in self.socket_consumers(group):
            try:
                service.remember_error(key, exc)
            except Exception as consumer_exc:
                self.consumer_error(service, consumer_exc)

    def pause_socket(self, group, exc):
        for service in self.socket_consumers(group):
            try:
                service.runtime.pause()
            except Exception as consumer_exc:
                self.consumer_error(service, consumer_exc)

    def stream_state(self, group, state, error=None):
        super().stream_state(group, state, error)
        self.update_consumer_stream_errors()

    def update_consumer_stream_errors(self):
        # Runs on every stream state change. Build each consumer's subscription
        # set at most once per call, and only when some group has an error:
        # rebuilding it per (consumer, group) pair made a reconnect storm cost
        # consumers x groups x subscribed tokens and could stall the event loop.
        errored = [
            (group, entry["error"]) for group, entry in self.streams.items() if entry.get("error")
        ]
        for service in tuple(self.services):
            if service.closed:
                continue
            ids = self.consumer_subscription_ids(service) if errored else ()
            errors = [
                error for group, error in errored if self.active_groups.get(group, set()) & ids
            ]
            current = errors[-1] if errors else None
            if service.scan_status.get("streamError") != current:
                service.scan_status["streamError"] = current
                try:
                    service.runtime.store.put("scan", service.scan_status)
                except Exception as exc:
                    self.consumer_error(service, exc)

    def remember_error(self, key, exc):
        super().remember_error(key, exc)
        for service in tuple(self.services):
            if not service.closed:
                try:
                    service.remember_error(key, exc)
                except Exception as consumer_exc:
                    self.consumer_error(service, consumer_exc)

    def _prepare_subscription_consumer(self, service, ids):
        for tid in tuple(ids):
            consumer = service.runtime.tokens[tid]
            source = self.runtime.tokens.setdefault(tid, consumer)
            if source.tick != consumer.tick:
                try:
                    # A mode which was not subscribed during a tick change
                    # must receive that control event before its new baseline.
                    service.message(
                        dict(
                            event_type="tick_size_change",
                            asset_id=tid,
                            market=consumer.condition_id,
                            timestamp=self._tick_at.get(tid, 0) // 1_000_000,
                            new_tick_size=f"{source.tick // 1_000_000}.{source.tick % 1_000_000:06d}",
                        ),
                        {tid},
                    )
                except Exception as exc:
                    self.consumer_error(service, exc)
        # A consumer can arrive with a previously connected book. Until the
        # shared source has a complete baseline, that old book cannot accept
        # deltas from the new connection as if it were still continuous.
        book_ready = _book_ready_reader(service.runtime)
        missing = {
            tid
            for tid in ids
            if (tid not in self.runtime.books or not self.runtime.books[tid].ready)
            and book_ready(tid)
        }
        if missing:
            try:
                service.runtime.disconnect(missing)
            except Exception as exc:
                self.consumer_error(service, exc)
        return True

    async def _sync_subscriptions(self):
        if self.closed:
            return
        services = [s for s in self.services if not s.closed]
        consumer_ids = {service: self.consumer_subscription_ids(service) for service in services}
        services = [service for service in services if not service.closed]
        consumer_ids = {service: consumer_ids[service] for service in services}
        monitored = set().union(*consumer_ids.values())
        # Keep connections still used by an unchanged consumer. A TEST reset or
        # filter reduction must not invalidate another mode's continuous books.
        protected_ids = set().union(
            *(
                ids
                for service, ids in consumer_ids.items()
                if self._subscription_monitored.get(service) == ids
            )
        )
        self.runtime.monitored = monitored
        for service in services:
            if not self._prepare_subscription_consumer(service, consumer_ids[service]):
                consumer_ids.pop(service)
                monitored = set().union(*consumer_ids.values())
                protected_ids.intersection_update(monitored)
                self.runtime.monitored = monitored
        services = [service for service in services if service in consumer_ids]
        # Existing sockets are subscription slots. Removing one consumer's IDs
        # changes subscriptions in place, so another consumer never reconnects
        # merely because TEST was cleared or closed.
        repack = False
        retiring = {}
        for group in list(self.tasks):
            if self.active_groups[group] & monitored:
                continue
            repack |= bool(self.active_groups[group] - self.unsupported_ticks.keys())
            self.active_groups[group] = set()
            retiring[group] = self.tasks.pop(group)
            retiring[group].cancel()
        if retiring:
            # Closing a socket removes all of its subscriptions. Drain empty
            # sockets together: serial close handshakes can otherwise exceed
            # the process shutdown grace period with a large public feed.
            try:
                await asyncio.gather(*retiring.values(), return_exceptions=True)
            finally:
                for group in retiring:
                    self.active_groups.pop(group, None)
                    self.streams.pop(group, None)
        for group in list(self.tasks):
            old = self.active_groups[group]
            current = old & monitored
            removed = old - current
            repack |= bool(removed - self.unsupported_ticks.keys())
            self.active_groups[group] = current
            ws = self.sockets.get(group)
            if removed and ws is not None:
                try:
                    await ws.send(
                        json.dumps({"operation": "unsubscribe", "assets_ids": sorted(removed)})
                    )
                except Exception:
                    # The socket's own heartbeat/retry loop owns reconnection.
                    pass
        # A large filter reduction can leave one token on every old socket.
        # Retain the fullest sockets and move only excess fragments; unaffected
        # subscriptions keep their connection and complete book baseline.
        minimum_groups = (len(monitored) + 199) // 200
        if repack and len(self.active_groups) > minimum_groups:
            ordered = sorted(self.active_groups, key=lambda g: (-len(self.active_groups[g]), g))
            protected_groups = {g for g in ordered if self.active_groups[g] & protected_ids}
            retained = [g for g in ordered if g in protected_groups]
            retained.extend(
                [g for g in ordered if g not in protected_groups][
                    : max(0, minimum_groups - len(retained))
                ]
            )
            retained_groups = set(retained)
            for group in ordered:
                if group in retained_groups:
                    continue
                moving = sorted(self.active_groups[group])
                # Stop the old owner before any await can deliver another old
                # snapshot. Closing the socket also removes its subscriptions.
                self.active_groups.pop(group, None)
                self.runtime.disconnect(moving)
                task = self.tasks.pop(group)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.streams.pop(group, None)
                for destination in retained:
                    active = self.active_groups[destination]
                    added = moving[: 200 - len(active)]
                    if not added:
                        continue
                    del moving[: len(added)]
                    active.update(added)
                    destination_ws = self.sockets.get(destination)
                    if destination_ws is not None:
                        try:
                            await destination_ws.send(
                                json.dumps({"operation": "subscribe", "assets_ids": added})
                            )
                        except Exception:
                            pass
                    self.stream_state(
                        destination,
                        "AWAITING_BOOKS",
                        self.streams.get(destination, {}).get("error"),
                    )
        assigned = set().union(*self.active_groups.values()) if self.active_groups else set()
        additions = sorted(monitored - assigned)
        for group, active in self.active_groups.items():
            added = additions[: 200 - len(active)]
            if not added:
                continue
            del additions[: len(added)]
            active.update(added)
            ws = self.sockets.get(group)
            if ws is not None:
                try:
                    await ws.send(json.dumps({"operation": "subscribe", "assets_ids": added}))
                except Exception:
                    pass
            self.stream_state(group, "AWAITING_BOOKS", self.streams.get(group, {}).get("error"))
        for i in range(0, len(additions), 200):
            self._next_group += 1
            group = (f"public-{self._next_group}",)
            self.active_groups[group] = set(additions[i : i + 200])
            self.tasks[group] = asyncio.create_task(self.socket(group))
        for service in services:
            pending = service._availability_subscribe_pending & consumer_ids[service]
            for group, active in self.active_groups.items():
                requested = pending & active
                ws = self.sockets.get(group)
                if requested and ws is not None:
                    try:
                        await ws.send(
                            json.dumps({"operation": "subscribe", "assets_ids": sorted(requested)})
                        )
                        service._availability_subscribe_pending.difference_update(requested)
                    except Exception:
                        pass
        self.runtime.release_unmonitored()
        for group in tuple(self.streams):
            self.refresh_stream_readiness(group)
        self.update_consumer_stream_errors()
        for service in services:
            try:
                book_ready = _book_ready_reader(service.runtime)
                for tid in consumer_ids[service]:
                    source = self.runtime.books.get(tid)
                    if (
                        source is not None
                        and source.ready
                        and not book_ready(tid)
                        and source.timestamp >= service._availability_timestamp_floor.get(tid, 0)
                        and tid not in service._availability_fresh_pending
                    ):
                        # Copy values, including the original venue timestamp;
                        # no Book or TEST consumption object is shared.
                        bids = list(source.bid.external.items())
                        asks = list(source.ask.external.items())
                        if service._snapshot_matches_tick(tid, bids, asks):
                            service.runtime.book(tid, bids, asks, source.timestamp)
                            service._availability_timestamp_floor.pop(tid, None)
                service.runtime.release_unmonitored()
            except Exception as exc:
                self.consumer_error(service, exc)
        for service in self.consumer_versions.keys() - self.services:
            del self.consumer_versions[service]
            self.consumer_market_scopes.pop(service, None)
        self._subscription_monitored = consumer_ids

    def diagnostics_for(self, service):
        groups = []
        if not self.streams:
            return self.feed.diagnostics(groups)
        subscribed = self.consumer_subscription_ids(service)
        book_ready = _book_ready_reader(service.runtime)
        for group in sorted(self.streams):
            ids = self.active_groups.get(group, set()) & subscribed
            if not ids:
                continue
            missing = [tid for tid in sorted(ids) if not book_ready(tid)]
            task = self.tasks.get(group)
            entry = dict(self.streams[group])
            if not missing and entry.get("state") == "AWAITING_BOOKS":
                entry["state"] = "READY"
            elif missing and entry.get("state") == "READY":
                entry["state"] = "AWAITING_BOOKS"
            groups.append(
                dict(
                    entry,
                    tokenCount=len(ids),
                    readyBookCount=len(ids) - len(missing),
                    missingTokenIds=missing,
                    taskRunning=task is not None and not task.done(),
                )
            )
        return self.feed.diagnostics(groups)

    def _deliver_message(self, service, msg, allowed, _prepared):
        service.message(msg, self._consumer_allowed(service, allowed))

    def _consumer_allowed(self, service, allowed):
        """allowed & consumer_subscription_ids(service), without building the full set.

        Only for the original subscription rule (monitored minus unavailable);
        anything else keeps the original full intersection.
        """
        if (
            getattr(service.desired_subscription_ids, "__func__", None)
            is MarketService.desired_subscription_ids
            and type(self).consumer_subscription_ids in ORIGINAL_CONSUMER_ID_RULES
        ):
            try:
                monitored = service.runtime.monitored
                unavailable = getattr(service.runtime, "market_availability", {})
                if type(monitored) is set and type(unavailable) is dict:
                    return {
                        tid
                        for tid in allowed
                        if tid in monitored
                        and tid not in unavailable
                        and tid not in service.unsupported_ticks
                    }
            except Exception:
                pass  # The original path below owns error reporting.
        return allowed & self.consumer_subscription_ids(service)

    def message(self, msg, allowed, *, _prepared=None):
        if self.closed:
            return
        allowed = set(allowed)
        kind = msg.get("event_type")
        if kind in ("new_market", "market_resolved"):
            return self._notice(msg, allowed)
        resync = None
        if self.unsupported_ticks and kind != "tick_size_change":
            allowed.difference_update(self.unsupported_ticks)
        ts = int(msg.get("timestamp", 0)) * 1_000_000
        if kind == "book":
            tid = msg.get("asset_id")
            if tid not in allowed or msg.get("market") != self.runtime.tokens[tid].condition_id:
                return
            if ts < self._availability_timestamp_floor.get(tid, 0):
                return
            bids = (
                _prepared.book_levels("bids")
                if _prepared is not None
                else [(micros(x["price"]), micros(x["size"])) for x in msg["bids"]]
            )
            asks = (
                _prepared.book_levels("asks")
                if _prepared is not None
                else [(micros(x["price"]), micros(x["size"])) for x in msg["asks"]]
            )
            if not self._snapshot_matches_tick(tid, bids, asks):
                return
            checked = self.feed.snapshot(self.runtime, tid, msg, ts)
            if not isinstance(checked, dict):
                return checked
            if checked is not msg:
                msg, _prepared = checked, None
                ts = int(msg["timestamp"]) * 1_000_000
            if not self.runtime.books[tid].snapshot(bids, asks, ts):
                return
            self._availability_timestamp_floor.pop(tid, None)
        elif kind == "price_change":
            filtered, resync = self.feed.changes(self.runtime, allowed, msg)
            if filtered is not msg:
                msg, _prepared = filtered, None
            for index, change in enumerate(msg.get("price_changes", [])):
                tid = change.get("asset_id")
                if tid not in allowed or msg.get("market") != self.runtime.tokens[tid].condition_id:
                    continue
                side = (
                    "BID"
                    if change.get("side") == "BUY"
                    else "ASK"
                    if change.get("side") == "SELL"
                    else None
                )
                if side:
                    book = self.runtime.books[tid]
                    book.delta(
                        side,
                        _prepared.change_level(index)
                        if _prepared is not None
                        else [(micros(change["price"]), micros(change["size"]))],
                        max(ts, book.timestamp) if change.get("epoch") else ts,
                    )
        elif kind == "tick_size_change":
            tid = msg.get("asset_id")
            if tid not in allowed or msg.get("market") != self.runtime.tokens[tid].condition_id:
                return
            tick = self._new_tick(self.runtime.tokens[tid], msg, ts)
            if tick is None:
                return
            if tick not in SUPPORTED_CLOB_TICKS:
                self.unsupported_ticks[tid] = tick
            else:
                self.unsupported_ticks.pop(tid, None)
            self.runtime.tokens[tid] = replace(self.runtime.tokens[tid], tick=tick)
            self._reset_tick_book(tid, tick, ts)
        for service in tuple(self.services):
            if service.closed:
                continue
            try:
                if kind == "tick_size_change" and tid in service.unsupported_ticks:
                    if tid in service.runtime.tokens:
                        service.message(msg, {tid})
                else:
                    self._deliver_message(service, msg, allowed, _prepared)
            except Exception as exc:
                self.consumer_error(service, exc)
        if kind == "tick_size_change":
            return tid
        return resync
