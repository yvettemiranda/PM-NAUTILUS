"""Deterministic PM rules. No orders, persistence, clocks or network side effects."""

from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from typing import Callable, Literal

from .config import SCALE, Preferences
from .order_terms import (
    MIN_MARKETABLE_BUY_NOTIONAL,
    SUPPORTED_CLOB_TICKS,
    normalize_sell,
    OrderTermsError,
    sell_minimum,
    canonical_buy_taker,
)

Level = tuple[int, int]


def ceil_div(n: int, d: int) -> int:
    return (n + d - 1) // d


def cost(price: int, qty: int) -> int:
    return price * qty // SCALE


def affordable(budget: int, price: int) -> int:
    return (budget * 100 // price) * 10_000 if price > 0 and budget > 0 else 0


def target_price(price: int, tick: int, config: Preferences) -> int:
    if tick <= 0:
        raise ValueError("tick must be positive")
    raw = max(price + config.increase, ceil_div(price * config.multiplier, SCALE))
    return min(990_000, ceil_div(raw, tick) * tick)


@dataclass(frozen=True, slots=True, weakref_slot=True)
class Fees:
    enabled: bool
    rate: int = 0
    exponent: int = 1

    def __post_init__(self):
        if type(self.enabled) is not bool or not 0 <= self.rate <= SCALE:
            raise ValueError("费用状态/费率无效")
        if type(self.exponent) is not int or not 0 <= self.exponent <= 10:
            raise ValueError("费用指数无效")
        if not self.enabled and self.rate:
            raise ValueError("禁用费用时费率应为0")

    def fee(self, qty: int, price: int) -> int:
        if not self.enabled or not qty or not 0 < price < SCALE:
            return 0
        # The exchange quotes fees to five USDC decimals (10 micro-units).
        # Keep all intermediate terms exact before truncating to that precision.
        curve = (price * (SCALE - price)) ** self.exponent
        denominator = SCALE * (SCALE * SCALE) ** self.exponent
        return (qty * self.rate * curve // (denominator * 10)) * 10


@lru_cache(maxsize=256)
def _worst_buy_fee_ratio(fees: Fees, tick: int, limit: int) -> Fraction:
    """Upper bound for fee / pre-fee cash at any permitted execution tick."""
    if not fees.enabled or not fees.rate:
        return Fraction(0)
    if tick not in SUPPORTED_CLOB_TICKS or limit < tick:
        raise ValueError("无法按当前价格档位保证买入含费预算")
    high = min(limit, SCALE - tick) // tick * tick
    # For e >= 2, p^(e-1) * (1-p)^e increases up to
    # p=(e-1)/(2e-1), then decreases. Its exact discrete maximum is
    # therefore at a neighboring executable tick (or an interval endpoint).
    # e=0 and e=1 are decreasing, so their maximum is the first tick.
    candidates = {tick}
    if fees.exponent >= 2:
        below = SCALE * (fees.exponent - 1) // ((2 * fees.exponent - 1) * tick) * tick
        candidates.update((high, max(tick, min(high, below)), max(tick, min(high, below + tick))))
    worst = Fraction(0)
    for p in candidates:
        if fees.exponent:
            ratio = Fraction(
                fees.rate * p ** (fees.exponent - 1) * (SCALE - p) ** fees.exponent,
                SCALE ** (2 * fees.exponent),
            )
        else:
            ratio = Fraction(fees.rate, p)
        worst = max(worst, ratio)
    return worst


def signed_buy_notional(budget: int, fees: Fees, tick: int, limit: int) -> int:
    """Largest cent-precision CLOB maker amount whose all-in cost fits budget.

    The pinned SDK rounds market BUY makerAmount down to two decimals. A fee
    bound over *all* executable prices protects partial fills at different
    levels, rather than relying on the preview's best Ask or the limit price.
    """
    if budget <= 0:
        return 0
    ratio = _worst_buy_fee_ratio(fees, tick, limit)
    # For integer notional/budget, n + ceil(n * ratio) <= budget is exactly
    # n * (denominator + numerator) <= budget * denominator.
    cents = budget * ratio.denominator // (10_000 * (ratio.denominator + ratio.numerator))
    return cents * 10_000


def valid_asset_id(value):
    return (
        type(value) is str
        and 1 <= len(value) <= 78
        and value.isascii()
        and value.isdecimal()
        and (len(value) == 1 or value[0] != "0")
        and int(value) < 2**256
    )


@dataclass(frozen=True, slots=True, weakref_slot=True)
class Token:
    token_id: str
    event_id: str
    market_id: str
    condition_id: str
    direction: str
    result_count: int
    neg_risk: bool
    opened_ns: int
    ends_ns: int
    fees: Fees
    min_size: int
    tick: int
    event_title: str = ""
    question: str = ""
    slug: str = ""
    category_ids: tuple[str, ...] = ()
    category_labels: tuple[str, ...] = ()
    game_start_ns: int | None = None
    open: bool = True
    independent_market: bool = False
    augmented_neg_risk: bool = False
    # Pre-migration ledgers and tapes contain CTF assets only.
    protocol_version: str = "v1"

    def __post_init__(self):
        if self.protocol_version not in ("v1", "v2"):
            raise ValueError("不支持的市场协议版本")
        if self.protocol_version == "v2" and not valid_asset_id(self.token_id):
            raise ValueError("V2 仓位 ID 无效")

    def check_mode(self, mode):
        if self.protocol_version != "v1" and mode != "TEST":
            raise ValueError("Protocol V2 仅支持 TEST")

    def check_update(self, previous):
        if previous is None:
            return
        if self.protocol_version != previous.protocol_version or (
            self.protocol_version == "v2"
            and (self.market_id, self.condition_id, self.direction)
            != (previous.market_id, previous.condition_id, previous.direction)
        ):
            raise ValueError("合约协议或身份发生改变")

    def progress(self, now: int) -> Fraction:
        return Fraction((now - self.opened_ns) * 100, self.ends_ns - self.opened_ns)


def static_reason(t: Token, c: Preferences, now: int, official_tags: set[str]) -> str | None:
    if (
        not t.open
        or not t.condition_id
        or (t.independent_market and not c.includeIndependentMultiMarkets)
        or (t.augmented_neg_risk and not c.includeAugmentedNegRisk)
    ):
        return "CLOSED"
    kind = "BINARY" if t.result_count == 2 else "TERNARY" if t.result_count == 3 else "MULTI"
    if t.result_count < 2 or kind not in c.marketTypes:
        return "RESULT_COUNT"
    if not c.allCategories and not set(t.category_ids) & set(c.selectedCategoryIds) & official_tags:
        return "CATEGORY"
    if t.game_start_ns is not None and now >= t.game_start_ns:
        return "GAME_START"
    duration = t.ends_ns - t.opened_ns
    day = 86_400_000_000_000
    if duration <= 0:
        return "DURATION_MISSING"
    if duration < c.minMarketDurationDays * day:
        return "DURATION_BELOW_MIN"
    if duration > c.maxMarketDurationDays * day:
        return "DURATION_ABOVE_MAX"
    if now < t.opened_ns:
        return "PROGRESS_BELOW_ZERO"
    if now >= t.ends_ns:
        return "CLOSED"
    if (now - t.opened_ns) * 100 > c.maxMarketProgressPercent * duration:
        return "PROGRESS_ABOVE_MAX"
    return None


def quote_reason(t: Token, c: Preferences, bids: list[Level], asks: list[Level], budget: int):
    if not asks:
        return "ASK_MISSING"
    if not bids:
        return "BID_MISSING"
    bid, ask = max(p for p, q in bids if q), min(p for p, q in asks if q)
    if ask < c.min_price:
        return "ASK_BELOW_MIN"
    if ask > c.max_price:
        return "ASK_ABOVE_MAX"
    if bid * 100 < ask * c.minBidAskRatioPercent:
        return "BID_ASK_RATIO"
    if t.tick not in SUPPORTED_CLOB_TICKS or any(p % t.tick for p, q in bids + asks if q):
        return "TICK_SIZE"
    if t.min_size <= 0:
        return "MIN_ORDER_SIZE"
    if canonical_buy_taker(budget, ask, t.tick) < t.min_size:
        return "ORDER_BUDGET"
    return None


@dataclass(frozen=True)
class Fill:
    price: int
    gross: int
    net: int
    amount: int
    fee: int
    target: int = 0


def plan_buy(
    asks: list[Level],
    budget: int,
    limit: int,
    minimum: int,
    fees: Fees,
    tick: int,
    config: Preferences,
    quote_budget: int | None = None,
) -> list[Fill]:
    if config.buyBestLevelOnly:
        best = min((p for p, q in asks if 0 < p <= limit and q > 0), default=0)
        if not best:
            return []
        if best < limit and quote_budget is not None:
            quote_budget = min(quote_budget, signed_buy_notional(budget, fees, tick, best))
        limit = best
    if quote_budget is None:
        quote_budget = signed_buy_notional(budget, fees, tick, limit)
    levels = sorted((p, q) for p, q in asks if 0 < p <= limit and q > 0)
    if not levels or canonical_buy_taker(quote_budget, levels[0][0], tick) < minimum:
        return []
    fills = []
    for p, depth in levels:
        q = min(depth, canonical_buy_taker(quote_budget, p, tick))
        if cost(p, q) + fees.fee(q, p) <= budget:
            lo = q
        else:
            lo, hi = 0, q
            while lo < hi:
                candidate = (lo + hi + 1) // 2
                if cost(p, candidate) + fees.fee(candidate, p) <= budget:
                    lo = candidate
                else:
                    hi = candidate - 1
        q = lo
        amount = cost(p, q)
        fee = fees.fee(q, p)
        total = amount + fee
        if amount <= 0 or q <= 0:
            continue
        fills.append(Fill(p, q, q, total, fee, target_price(p, tick, config)))
        budget -= total
        quote_budget -= amount
        if budget <= 0 or quote_budget <= 0:
            break
    return fills


@dataclass(frozen=True)
class Target:
    id: str
    price: int
    qty: int
    created: int


@dataclass(frozen=True)
class SellBatch:
    targets: tuple[Target, ...]
    limit: int
    quantity: int
    fills: tuple[Fill, ...]


def sell_batches(
    bids: list[Level],
    targets: list[Target],
    minimum: int,
    fees: Fees,
    tick=None,
    *,
    first_only=False,
):
    """Stable grouping and shared depth, used by previews and submitted sell batches."""
    depth = dict(bids)
    ordered_prices = sorted(depth, reverse=True)
    batches = []
    grouped: list[Target] = []
    quantity = 0
    for t in sorted(targets, key=lambda x: (x.price, x.created, x.id)):
        if t.qty <= 0:
            continue
        grouped.append(t)
        quantity += t.qty
        if quantity < (sell_minimum(minimum) if tick is not None else minimum):
            continue
        limit = max(x.price for x in grouped)
        executable = quantity
        if tick is not None:
            try:
                terms = normalize_sell(quantity, limit, tick, minimum)
            except OrderTermsError:
                grouped, quantity = [], 0
                continue
            executable, limit = terms.quantity, terms.limit
        remain = executable
        fills = []
        for p in ordered_prices:
            if p < limit:
                break
            if not 0 < p < SCALE:
                continue
            q = min(remain, depth[p])
            if q <= 0:
                continue
            fee = fees.fee(q, p)
            fills.append(Fill(p, q, q, max(0, cost(p, q) - fee), fee))
            depth[p] -= q
            remain -= q
            if remain == 0:
                break
        if fills:
            batches.append(SellBatch(tuple(grouped), limit, executable, tuple(fills)))
            if first_only:
                return batches
        grouped, quantity = [], 0
    return batches


@dataclass(frozen=True)
class Preview:
    token: Token
    fills: tuple[Fill, ...]
    bid: int
    ask: int
    budget: int
    exit_coverage: int
    target_proceeds: int

    @property
    def spent(self):
        return sum(f.amount for f in self.fills)

    @property
    def quantity(self):
        return sum(f.net for f in self.fills)

    def rank(self, config: Preferences, now: int):
        return (
            -Fraction(self.bid, max(f.target for f in self.fills)),
            -Fraction(self.exit_coverage, self.quantity),
            -Fraction(self.spent, self.budget),
            -Fraction(self.bid, self.ask),
            -Fraction(self.target_proceeds - self.spent, self.spent),
            self.token.progress(now) * (1 if config.candidateSortDirection == "ASC" else -1),
            self.token.market_id,
            self.token.direction,
            self.token.token_id,
        )


def preview(
    t: Token,
    c: Preferences,
    bids: list[Level],
    asks: list[Level],
    available: int,
    cycle_budget: int,
    *,
    quote_counts=None,
) -> Preview | None:
    reason = quote_reason(t, c, bids, asks, available)
    if quote_counts is not None:
        key = reason or "QUOTE_PASS"
        quote_counts[key] = quote_counts.get(key, 0) + 1
    if reason:
        return None
    if t.tick not in SUPPORTED_CLOB_TICKS:
        return None
    limit = min(p for p, q in asks if q) if c.buyBestLevelOnly else c.max_price
    preliminary_quote = signed_buy_notional(available, t.fees, t.tick, limit)
    preliminary = plan_buy(asks, available, limit, t.min_size, t.fees, t.tick, c, preliminary_quote)
    if not preliminary:
        return None
    signed_limit = max(f.price for f in preliminary)
    quote_budget = signed_buy_notional(available, t.fees, t.tick, signed_limit)
    fills = plan_buy(asks, available, signed_limit, t.min_size, t.fees, t.tick, c, quote_budget)
    if not fills:
        return None
    if canonical_buy_taker(quote_budget, signed_limit, t.tick) < t.min_size:
        return None
    targets = [Target(str(i), f.target, f.net, i) for i, f in enumerate(fills)]
    batches = sell_batches(bids, targets, t.min_size, t.fees, tick=t.tick)
    coverage = sum(f.net for b in batches for f in b.fills)
    proceeds = sum(max(0, cost(f.target, f.net) - t.fees.fee(f.net, f.target)) for f in fills)
    return Preview(
        t,
        tuple(fills),
        max(p for p, q in bids if q),
        min(p for p, q in asks if q),
        cycle_budget,
        min(coverage, sum(f.net for f in fills)),
        proceeds,
    )


def meets_marketable_buy_minimum(p: Preview, cash: int) -> bool:
    """Whether the BUY this preview would submit clears the venue's USD floor.

    TEST execution and the LIVE signer both size the order as the fee-safe
    signed notional of ``cash`` at the preview's highest fill price. A smaller
    amount is rejected by the CLOB, so neither mode may treat it as a trade.
    """
    limit = max(f.price for f in p.fills)
    notional = signed_buy_notional(cash, p.token.fees, p.token.tick, limit)
    return notional >= MIN_MARKETABLE_BUY_NOTIONAL


def arbitrate(
    previews: list[Preview],
    c: Preferences,
    now: int,
    *,
    cycle_id: Callable[[Token], str] | None = None,
) -> Preview | None:
    if not previews:
        return None
    keys = {p.token.event_id if cycle_id is None else cycle_id(p.token) for p in previews}
    if len(keys) != 1:
        raise ValueError("仲裁必须属于同一Event" if cycle_id is None else "仲裁必须属于同一周期")
    return min(previews, key=lambda p: p.rank(c, now))


@dataclass
class StopLoss:
    enabled: bool
    multiplier: int
    state: Literal["WATCHING", "ARMED", "EXITING", "STOPPED"] = "WATCHING"
    gross: int = 0
    weighted: int = 0
    first_ns: int | None = None
    last_ns: int | None = None
    last_version: str | None = None

    @property
    def threshold(self):
        return max(1, (self.weighted // self.gross) * self.multiplier // SCALE) if self.gross else 0

    def add(self, price: int, gross: int):
        self.gross += gross
        self.weighted += price * gross
        if self.state not in ("EXITING", "STOPPED"):
            self.state = "WATCHING"
            self.first_ns = self.last_ns = self.last_version = None

    def observe(self, bid: int | None, version: str | None, now: int, ready: bool):
        if not self.enabled or self.state in ("EXITING", "STOPPED") or not ready:
            return
        if bid is None or bid <= 0 or not version:
            return
        if self.last_ns is not None and now < self.last_ns:
            return
        if bid >= self.threshold:
            self.state = "WATCHING"
            self.first_ns = self.last_ns = self.last_version = None
            return
        if version == self.last_version:
            return
        if self.first_ns is None:
            self.first_ns = now
            self.state = "ARMED"
        elif now - self.first_ns >= 30_000_000_000:
            self.state = "EXITING"
        self.last_ns, self.last_version = now, version
