"""Synchronous price/quantity decisions. No I/O, journal writes or submission."""

from dataclasses import dataclass
from typing import Literal

from .order_terms import sell_minimum
from .rules import Level, Preview, Target, Token, sell_batches


@dataclass(frozen=True, slots=True)
class OrderPlan:
    """Ephemeral result for the current evaluation only, never a queued order."""

    token: Token
    side: Literal["BUY", "SELL"]
    kind: Literal["BUY", "TARGET", "STOP"]
    quantity: int
    limit: int
    cash: int = 0
    execution_limit: int | None = None
    targets: tuple[str, ...] = ()


def entry_order(winner: Preview, max_price: int, cash: int) -> OrderPlan:
    # The strategy cap and executable worst price have distinct roles for FAK.
    return OrderPlan(
        winner.token,
        "BUY",
        "BUY",
        sum(f.gross for f in winner.fills),
        max_price,
        cash=cash,
        execution_limit=max(f.price for f in winner.fills),
    )


def exit_order(
    token: Token,
    bids: list[Level],
    *,
    stopping: bool,
    quantity: int,
    targets,
) -> OrderPlan | None:
    if (
        stopping
        and max((price for price, size in bids if size), default=None)
        and quantity >= sell_minimum(token.min_size)
    ):
        return OrderPlan(token, "SELL", "STOP", quantity, min(p for p, size in bids if size))

    # Compute only the first executable group. The next one has to be planned
    # again from the depth, fees and residual quantities after this order.
    batches = sell_batches(
        bids,
        [Target(row["id"], row["price"], row["qty"], row["created"]) for row in targets],
        token.min_size,
        token.fees,
        tick=token.tick,
        first_only=True,
    )
    if not batches:
        return None
    batch = batches[0]
    return OrderPlan(
        token,
        "SELL",
        "TARGET",
        batch.quantity,
        batch.limit,
        targets=tuple(target.id for target in batch.targets),
    )
