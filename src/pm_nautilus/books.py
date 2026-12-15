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
        incoming = self.validate(levels)
        if snapshot:
            incoming = {p: incoming.get(p, 0) for p in self.external.keys() | incoming.keys()}
        for p, qty in incoming.items():
            if self.external.get(p, 0) != qty:
                # Private cache state is deliberately not a dataclass field:
                # persisted books retain only external/consumed quantities.
                self._content_version = None
            # A reduction removes available public depth first. Consumed shadow size
            # remains up to new public size; later growth releases only the new size.
            consumed = min(self.consumed.get(p, 0), qty)
            if consumed:
                self.consumed[p] = consumed
            else:
                self.consumed.pop(p, None)
            self.external[p] = qty
            if qty == 0:
                self.external.pop(p, None)
                self.consumed.pop(p, None)

    @property
    def version(self):
        version = getattr(self, "_content_version", None)
        if version is None:
            version = sha256(repr(sorted(self.external.items())).encode()).hexdigest()
            self._content_version = version
        return version

    def available(self):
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
    _feed_retired_epochs = ()
    bid: Side = field(default_factory=Side)
    ask: Side = field(default_factory=Side)
    ready: bool = False
    timestamp: int = 0
    revision: int = 0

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
        Side.validate(bids)
        Side.validate(asks)
        self.bid.update(bids)
        self.ask.update(asks)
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
        self._feed_retired_epochs = ()
