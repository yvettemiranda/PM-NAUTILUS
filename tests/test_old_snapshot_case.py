"""已确认的盘口序号不能被缓存快照清除。"""

import asyncio

from test_market_efficiency import public_book
from test_market_feed import level, update
from test_runtime import setup

from pm_nautilus.market import MarketService


def test_old_unsequenced_snapshot_does_not_hide_a_gap(tmp_path):
    """同一连接上，严重过期的无序号快照不能使后续跳号被视为连续更新。"""
    runtime, _, token = setup(tmp_path)
    service = MarketService(runtime)
    allowed = {"1"}
    now = 1_798_255_000_000
    try:
        service.message(
            public_book(token, timestamp=now, quantity="11") | {"epoch": "a", "seq": 100},
            allowed,
        )
        book = runtime.books["1"]
        assert book.ready and book.bid.external == {15_000: 11_000_000}
        service.message(public_book(token, timestamp=now - 600_000, quantity="83"), allowed)
        stale_visible = book.ready and book.bid.external.get(15_000) == 83_000_000
        service.message(update(level(120, 47), at=now + 1000), allowed)
        assert (stale_visible, book.ready) == (False, False), (
            "已连接盘口采用了早 10 分钟的缓存快照，或在序号 100 跳至 120 后仍可用",
            book.bid.external,
            book._feed_cursor,
        )
    finally:
        asyncio.run(service.close())
        runtime.close()
