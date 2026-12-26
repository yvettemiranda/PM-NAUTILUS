"""Independent side state; only observed additions replenish TEST liquidity."""

from dataclasses import dataclass, field
from hashlib import sha256
from .rules import Level


@dataclass
class Side:
    external: dict[int, int] = field(default_factory=dict)
    consumed: dict[int, int] = field(default_factory=dict)

    @staticmethod
    def validate(levels) -> dict[int, int]:
        # Validate the whole update before mutating anything, so one bad level
        # can never leave a half-applied side (or one side of a snapshot).
        incoming = dict(levels)
        for p, qty in incoming.items():
            if not 0 < p < 1_000_000 or qty < 0:
                raise ValueError("非法盘口数值")
        return incoming

    def update(self, levels: list[Level], snapshot: bool = True):
        self._apply(self.validate(levels), snapshot)

    def _apply(self, incoming, snapshot):
        # Keep the existing level order even on reconnect. Empty shadow
        # depth is common and requires no per-level accounting.
        if snapshot:
            if not self.consumed and 0 not in incoming.values():
                if self.external == incoming:
                    return
                if self.external.keys() == incoming.keys():
                    # Changed sizes only. Updating existing keys preserves their
                    # insertion order, including on a reordered venue snapshot.
                    self.external.update(incoming)
                    self._content_version = None
                    return
            incoming = {p: incoming.get(p, 0) for p in self.external.keys() | incoming.keys()}
        for p, qty in incoming.items():
            if self.external.get(p, 0) != qty:
                # Private cache state is deliberately not a dataclass field:
                # persisted books retain only external/consumed quantities.
                self._content_version = None
            # A reduction removes available public depth first. Consumed shadow size
            # remains up to new public size; later growth releases only the new size.
            if p in self.consumed:
                consumed = min(self.consumed[p], qty)
                if consumed:
                    self.consumed[p] = consumed
                else:
                    self.consumed.pop(p)
            if qty:
                self.external[p] = qty
            else:
                self.external.pop(p, None)

    @property
    def version(self):
        version = getattr(self, "_content_version", None)
        if version is None:
            version = sha256(repr(sorted(self.external.items())).encode()).hexdigest()
            self._content_version = version
        return version

    def available(self):
        if not self.consumed:
            return [(p, q) for p, q in self.external.items() if q > 0]
        return [
            (p, q - self.consumed.get(p, 0))
            for p, q in self.external.items()
            if q > self.consumed.get(p, 0)
        ]

    def consume(self, price: int, qty: int):
        if qty < 0 or qty > self.external.get(price, 0) - self.consumed.get(price, 0):
            raise ValueError("模拟成交超出可用深度")
        self.consumed[price] = self.consumed.get(price, 0) + qty


@dataclass
class Book:
    # Transport-only state. Never serialize a publisher cursor into the ledger
    # or restore it on a new connection.
    _feed_cursor = None
    _feed_resync = False
    _feed_pending_request = None
    _feed_recovery_at = 0
    _feed_retired_epochs = ()
    bid: Side = field(default_factory=Side)
    ask: Side = field(default_factory=Side)
    ready: bool = False
    timestamp: int = 0
    revision: int = 0

    def crossed(self) -> bool:
        """Check the same executable depth as the strategy (LIVE has no shadow)."""
        bids, asks = self.bid.external, self.ask.external
        if not bids or not asks or max(bids) <= min(asks):
            return False
        # A consumed TEST level cannot provide the other leg of a trade.
        return max((p for p, _ in self.bid.available()), default=0) > min(
            (p for p, _ in self.ask.available()), default=1_000_000
        )

    def best_ask_price(self) -> int | None:
        return min(
            (price for price, quantity in self.ask.external.items() if quantity), default=None
        )

    def available_best_ask(self) -> list[Level]:
        """Available TEST quantity at the public best Ask."""
        price = self.best_ask_price()
        if price is None:
            return []
        quantity = self.ask.external[price] - self.ask.consumed.get(price, 0)
        return [(price, quantity)] if quantity > 0 else []

    def snapshot(self, bids: list[Level], asks: list[Level], timestamp: int):
        # A reconnect snapshot establishes a new stream baseline. Venue snapshot
        # clocks can lag the old stream's delta clock (observed by 1 ms).
        # Preserve shadow consumption; reject regressions again once ready.
        if self.ready and timestamp < self.timestamp:
            return False
        # Both sides must validate before either can change. Apply the
        # same validated mappings rather than reconstructing them twice.
        bid_levels = Side.validate(bids)
        ask_levels = Side.validate(asks)
        self.bid._apply(bid_levels, True)
        self.ask._apply(ask_levels, True)
        self.timestamp, self.ready = timestamp, True
        self.revision += 1
        return True

    def delta(self, side: str, levels: list[Level], timestamp: int):
        if not self.ready or timestamp < self.timestamp:
            return False
        (self.bid if side == "BID" else self.ask).update(levels, False)
        self.timestamp = timestamp
        self.revision += 1
        return True

    def disconnect(self):
        self.ready = False
        self._feed_cursor = None
        self._feed_resync = False
        self._feed_pending_request = None
        self._feed_recovery_at = 0
        self._feed_retired_epochs = ()
