"""Version-pinned Nautilus components; no independent order/position state machine."""

from decimal import Decimal
from functools import lru_cache
import asyncio

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.config import ExecEngineConfig
from nautilus_trader.data.engine import DataEngine
from nautilus_trader.execution.engine import ExecutionEngine
from nautilus_trader.model.currencies import pUSD
from nautilus_trader.model.data import BookOrder, OrderBookDelta, OrderBookDeltas
from nautilus_trader.model.enums import AssetClass, BookAction, OrderSide
from nautilus_trader.model.events import OrderInitialized
from nautilus_trader.model.identifiers import InstrumentId, Symbol, TraderId
from nautilus_trader.model.instruments import BinaryOption
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders.unpacker import OrderUnpacker
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.risk.engine import RiskEngine
from .config import SCALE


# Nautilus Price/Quantity values are immutable. Book prices sit on a small
# tick grid and sizes repeat, so identical conversions are reused.
@lru_cache(maxsize=65_536)
def quantity(n):
    return Quantity.from_str(f"{Decimal(n) / SCALE:.6f}")


@lru_cache(maxsize=8_192)
def price(n):
    return Price.from_str(f"{Decimal(n) / SCALE:.6f}")


def instrument_id(t):
    return InstrumentId.from_str(f"{t.condition_id}-{t.token_id}.POLYMARKET")


def make_instrument(t):
    return BinaryOption(
        instrument_id(t),
        Symbol(t.token_id),
        AssetClass.ALTERNATIVE,
        pUSD,
        6,
        6,
        price(t.tick),
        quantity(1),
        t.opened_ns,
        t.ends_ns,
        0,
        0,
        outcome=t.direction,
        description=t.question or t.token_id,
        info={
            "neg_risk": t.neg_risk,
            "negRisk": t.neg_risk,
            "feeSchedule": {
                "rate": float(Decimal(t.fees.rate) / SCALE),
                "exponent": t.fees.exponent,
            },
        },
    )


class Native:
    def __init__(self, owner, clock=None):
        self.owner = owner
        self.clock = clock or LiveClock()
        self.trader_id = TraderId("PM-TEST-001" if owner.mode == "TEST" else "PM-LIVE-001")
        self.bus = MessageBus(trader_id=self.trader_id, clock=self.clock)
        self.cache = Cache()
        self.portfolio = Portfolio(msgbus=self.bus, cache=self.cache, clock=self.clock)
        self.data = DataEngine(msgbus=self.bus, cache=self.cache, clock=self.clock)
        self.risk = RiskEngine(
            portfolio=self.portfolio, msgbus=self.bus, cache=self.cache, clock=self.clock
        )
        if owner.mode == "LIVE":
            from nautilus_trader.live.execution_engine import LiveExecutionEngine
            from nautilus_trader.live.config import LiveExecEngineConfig

            self.execution = LiveExecutionEngine(
                loop=asyncio.get_running_loop(),
                msgbus=self.bus,
                cache=self.cache,
                clock=self.clock,
                config=LiveExecEngineConfig(
                    allow_overfills=True,
                    reconciliation=True,
                    filter_unclaimed_external_orders=True,
                    filter_position_reports=True,
                    generate_missing_orders=False,
                    inflight_check_interval_ms=0,
                ),
            )
        else:
            self.execution = ExecutionEngine(
                msgbus=self.bus,
                cache=self.cache,
                clock=self.clock,
                config=ExecEngineConfig(allow_overfills=True),
            )
        self.strategy = None

    def register(self, strategy, client):
        self.strategy = strategy
        strategy.register(self.trader_id, self.portfolio, self.bus, self.cache, self.clock)
        self.execution.register_oms_type(strategy)
        self.execution.register_client(client)
        for tid in self.owner.store.historical_token_ids():
            self.ensure_instrument(self.owner.tokens[tid])
        # Initialize native order cache and rebuild positions by replaying canonical
        # native execution events. PM projection runs only after framework recovery.
        self.owner.replaying = True
        for _, e in self.owner.store.events():
            if isinstance(e, OrderInitialized):
                self.cache.add_order(OrderUnpacker.from_init(e))
            elif hasattr(e, "client_order_id"):
                ExecutionEngine.process(self.execution, e)
        self.owner.replaying = False
        from nautilus_trader.model.identifiers import ClientOrderId, VenueOrderId

        for oid, intent in self.owner.store.intents().items():
            if intent.get("venue_id") and self.cache.order(ClientOrderId(oid)) is not None:
                self.cache.add_venue_order_id(ClientOrderId(oid), VenueOrderId(intent["venue_id"]))
        self.bus.subscribe("events.order.*", self.owner.on_native, priority=100)
        for component in (self.data, self.risk, self.execution, strategy):
            component.start()

    def ensure_instrument(self, t):
        self._register_instrument(t, instrument_id(t))

    def _register_instrument(self, t, iid):
        if self.cache.instrument(iid) is None:
            self.data.process(make_instrument(t))
        self.owner.instrument_tokens[str(iid)] = t.token_id

    def _quote_instrument(self, t):
        # Reuse this publication's ID without retaining a token or skipping
        # cache checks after eviction. Preserve custom registration hooks.
        iid = instrument_id(t)
        ensure = self.ensure_instrument
        if getattr(ensure, "__func__", None) is _ORIGINAL_ENSURE:
            self._register_instrument(t, iid)
        else:
            ensure(t)
        return iid

    def _deferred(self, t):
        owner = self.owner
        defer = getattr(owner, "defer_native_quote", None)
        return defer is not None and defer(t)

    def feed(self, t, book, previous=None):
        """Publish complete public books through Nautilus DataEngine and Strategy.

        ``previous`` is the (bids, asks) external depth this book had just
        before its snapshot. When every earlier change of this book was already
        published here, only the changed levels are published: applying them
        gives the same L2 book as CLEAR plus every level, for a fraction of the
        objects. Anything else, or a snapshot with no changed level, publishes
        the complete book as before.
        """
        if self._deferred(t):
            return
        iid = self._quote_instrument(t)
        if previous is not None and getattr(book, "_native_revision", None) == book.revision - 1:
            deltas = self._changed_levels(iid, book, previous)
            if deltas:
                self.data.process(OrderBookDeltas(iid, deltas))
                book._native_revision = book.revision
                return
        deltas = [OrderBookDelta.clear(iid, 0, book.timestamp, book.timestamp)]
        remaining = len(book.bid.external) + len(book.ask.external)
        for side, depth in (
            (OrderSide.BUY, book.bid.external),
            (OrderSide.SELL, book.ask.external),
        ):
            for p, q in depth.items():
                remaining -= 1
                deltas.append(
                    OrderBookDelta(
                        iid,
                        BookAction.ADD,
                        BookOrder(side, price(p), quantity(q), 0),
                        0 if remaining else 128,
                        0,
                        book.timestamp,
                        book.timestamp,
                    )
                )
        self.data.process(OrderBookDeltas(iid, deltas))
        book._native_revision = book.revision

    @staticmethod
    def _changed_levels(iid, book, previous):
        changes = []
        for order_side, old, new in (
            (OrderSide.BUY, previous[0], book.bid.external),
            (OrderSide.SELL, previous[1], book.ask.external),
        ):
            if old == new:
                continue
            # Keep the same per-side ascending order, sorting only changes.
            prices = [p for p, q in new.items() if old.get(p, 0) != q]
            prices.extend(p for p, q in old.items() if q and p not in new)
            prices.sort()
            for p in prices:
                changes.append((order_side, p, new.get(p, 0)))
        return [
            OrderBookDelta(
                iid,
                BookAction.UPDATE if q else BookAction.DELETE,
                BookOrder(order_side, price(p), quantity(q), 0),
                128 if i == len(changes) - 1 else 0,
                0,
                book.timestamp,
                book.timestamp,
            )
            for i, (order_side, p, q) in enumerate(changes)
        ]

    def feed_delta(self, t, book, side, levels):
        """Publish accepted public changes without rebuilding unchanged levels."""
        if self._deferred(t):
            return
        iid = self._quote_instrument(t)
        order_side = OrderSide.BUY if side == "BID" else OrderSide.SELL
        # The common one-level price_change has no duplicate prices to fold.
        if (
            type(levels) is list
            and len(levels) == 1
            and type(pair := levels[0]) is tuple
            and len(pair) == 2
            and type(pair[0]) is type(pair[1]) is int
        ):
            values = levels
        else:
            values = list(dict(levels).items())
        deltas = [
            OrderBookDelta(
                iid,
                BookAction.UPDATE if q else BookAction.DELETE,
                BookOrder(order_side, price(p), quantity(q), 0),
                128 if i == len(values) - 1 else 0,
                0,
                book.timestamp,
                book.timestamp,
            )
            for i, (p, q) in enumerate(values)
        ]
        if deltas:
            self.data.process(OrderBookDeltas(iid, deltas))
        book._native_revision = book.revision

    def stop(self):
        for c in (self.strategy, self.execution, self.risk, self.data):
            if c is not None:
                c.stop()


_ORIGINAL_ENSURE = Native.ensure_instrument
