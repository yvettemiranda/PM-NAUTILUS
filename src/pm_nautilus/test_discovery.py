"""TEST keyset scan only. Preserve the raw values read by discovery."""

import codecs
import re
from typing import Any, TypedDict

import msgspec


class _Market(TypedDict, total=False):
    # normalize, _named_augmented_market, market_version, market_assets,
    # trading_eligible and scan's distinct-market count. Do not coerce values
    # or insert defaults: a missing field, null, false and 0 are distinct.
    id: Any
    conditionId: Any
    version: Any
    positionIds: Any
    clobTokenIds: Any
    outcomes: Any
    active: Any
    closed: Any
    archived: Any
    acceptingOrders: Any
    enableOrderBook: Any
    tradingEligible: Any
    resolutionStatus: Any
    negRisk: Any
    negRiskOther: Any
    groupItemTitle: Any
    title: Any
    question: Any
    feesEnabled: Any
    feeSchedule: Any
    orderPriceMinTickSize: Any
    orderMinSize: Any
    startDate: Any
    endDate: Any
    gameStartTime: Any
    tags: Any


class _Event(TypedDict, total=False):
    id: Any
    version: Any
    active: Any
    closed: Any
    archived: Any
    negRiskAugmented: Any
    negRisk: Any
    enableNegRisk: Any
    startDate: Any
    endDate: Any
    startTime: Any
    title: Any
    slug: Any
    tags: Any
    markets: list[_Market]


class _Page(TypedDict, total=False):
    events: list[_Event]
    next_cursor: Any


_PAGE = msgspec.json.Decoder(_Page, float_hook=float)
_LONG_NUMBER = re.compile(rb"[0-9]{10}")


def scan_page(raw, fallback):
    # msgspec can skip an ignored string without checking its UTF-8, or
    # skip conversion of an oversized integer. Neither may rescue a bad
    # response. Any 640 consecutive digits include 10 samples at stride 64
    # (640 is Python's smallest nonzero integer conversion limit).
    if type(raw) is not bytes or _LONG_NUMBER.search(raw[::64]):
        return fallback(raw)
    try:
        if not raw.isascii():
            decoder = codecs.getincrementaldecoder("utf-8")()
            for offset in range(0, len(raw), 65536):
                decoder.decode(raw[offset : offset + 65536])
            decoder.decode(b"", final=True)
        return _PAGE.decode(raw)
    except (msgspec.DecodeError, UnicodeError, RecursionError, OverflowError):
        pass
    return fallback(raw)
