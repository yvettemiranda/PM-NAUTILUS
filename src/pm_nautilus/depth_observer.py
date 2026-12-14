"""Bounded TEST telemetry. No order, cash, shadow book or database writes."""

import asyncio
from collections import Counter


class DepthObserver:
    delay = 0.25
    max_pending = 512

    def __init__(self, generation):
        self.generation = generation
        self.counts = {v: Counter() for v in ("v1", "v2")}
        self.pending = 0

    def snapshot(self, generation):
        return {
            "delayMs": int(self.delay * 1000),
            "byProtocol": {
                version: dict(row) if generation == self.generation else {}
                for version, row in self.counts.items()
            },
        }

    def observe(self, runtime, token, buy, fills, generation):
        if generation != self.generation:
            self.__init__(generation)
        row = self.counts[token.protocol_version]
        row["orders"] += 1
        if not fills:
            row["noFill"] += 1
            return
        row["buy" if buy else "sell"] += 1
        if self.pending >= self.max_pending:
            row["unknown"] += 1
            return
        loop = asyncio.get_running_loop()
        tid = token.token_id
        book = runtime.books.get(tid)
        due = loop.time() + self.delay
        levels = tuple((f.price, f.gross) for f in fills)

        def check():
            if generation != self.generation:
                return
            self.pending -= 1
            row["pending"] -= 1
            result = "unknown"
            try:
                if (
                    loop.time() - due <= 0.1
                    and not runtime.store._closed
                    and book is not None
                    and book.ready
                    and runtime.books.get(tid) is book
                    and tid not in runtime.market_recovering
                    and not runtime.market_is_unavailable(tid)
                ):
                    side = book.ask if buy else book.bid
                    result = depth_result(side.external, levels, buy)
            except Exception:
                # Observability must never affect order delivery or restart.
                pass
            row[result] += 1

        loop.call_at(due, check)
        self.pending += 1
        row["pending"] += 1


def depth_result(public, levels, buy):
    """Compare each cumulative price tier against the raw public book."""
    remaining = 0
    offers = iter(sorted(public.items(), reverse=not buy))
    offer = next(offers, None)
    for price, qty in sorted(levels, reverse=not buy):
        while offer and (offer[0] <= price if buy else offer[0] >= price):
            remaining += offer[1]
            offer = next(offers, None)
        remaining -= qty
        if remaining < 0:
            return "insufficient"
    return "covered"
