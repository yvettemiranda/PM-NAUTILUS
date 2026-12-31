"""Observed equity with separate TEST cost estimates. Never reconstruct past quotes."""

import asyncio
import time
from contextlib import nullcontext
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError

from .config import micros, units
from .views import portfolio_view

HOUR_MS = 60 * 60 * 1000
DAY_MS = 24 * HOUR_MS
MAX_CURVE_POINTS = 1000
CURVE_BATCH_ROWS = 500

_Amount = Annotated[str, Field(pattern=r"^-?\d{1,16}(\.\d{1,6})?$")]
_Reason = Literal["UNAVAILABLE", "RECOVERING", "NOT_READY", "CROSSED", "FAULT", "FAILED_CLAIM"]


class _Gap(BaseModel):
    unpricedCount: int = Field(ge=0)
    unpricedCost: _Amount
    reasons: list[_Reason] = Field(min_length=1, max_length=6)
    marketIds: list[str] = Field(max_length=3)
    estimatedTotal: _Amount | None
    estimatedPnl: _Amount | None


def _read_gap(details):
    # Bad optional diagnostics must not hide strict history or supply an estimate.
    try:
        gap = _Gap.model_validate_json(details, strict=True)
    except ValidationError:
        return None
    if not gap.unpricedCount or {"FAULT", "FAILED_CLAIM"}.intersection(gap.reasons):
        gap.estimatedPnl = gap.estimatedTotal = None
    return gap.model_dump()


def _gap_details(runtime, portfolio, unpriced):
    """Only missing TEST quotes permit a cost estimate, never account failures."""
    reasons = {reason for reason, _ in unpriced}
    fault = runtime.faulted or runtime.business.get("recovery_error")
    if fault:
        reasons.add("FAULT")
    if portfolio["failedRedemptionCount"]:
        reasons.add("FAILED_CLAIM")
    estimate = bool(unpriced) and not fault and not portfolio["failedRedemptionCount"]
    return _Gap(
        unpricedCount=len(unpriced),
        unpricedCost=portfolio["unpricedPositionCost"],
        reasons=sorted(reasons),
        marketIds=list(dict.fromkeys(str(mid) for _, mid in unpriced))[:3],
        estimatedTotal=portfolio["estimatedTotalFunds"] if estimate else None,
        estimatedPnl=portfolio["knownTotalPnl"] if estimate else None,
    ).model_dump_json()


def _copy_point(point):
    result = point.copy()
    if gap := point.get("gap"):
        result["gap"] = dict(gap, reasons=gap["reasons"].copy(), marketIds=gap["marketIds"].copy())
    return result


class PerformanceSampler:
    def __init__(self, runtime, *, read_only=False):
        self.runtime = runtime
        self.session = str(uuid4())
        self.error = None
        self.task = None
        db = runtime.store.db
        if not read_only:
            db.execute("""CREATE TABLE IF NOT EXISTS equity_samples(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                generation TEXT NOT NULL, session TEXT NOT NULL,
                at_ms INTEGER NOT NULL, pnl INTEGER, total INTEGER)""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS equity_generation ON equity_samples(generation,id)"
            )
            # Keep the strict history schema intact, including for old readers.
            if runtime.mode == "TEST":
                db.execute("""CREATE TABLE IF NOT EXISTS equity_gaps(
                    sample_id INTEGER PRIMARY KEY REFERENCES equity_samples(id),
                    details TEXT NOT NULL)""")
        # Cold, read-only TEST ledgers may predate gap recording. LIVE never
        # creates, reads or returns cost-estimated samples.
        with_gaps = (
            runtime.mode == "TEST"
            and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='equity_gaps'"
            ).fetchone()
        )
        self._select = "SELECT id,session,at_ms,pnl,total," + (
            "details FROM equity_samples LEFT JOIN equity_gaps ON sample_id=id "
            if with_gaps
            else "NULL FROM equity_samples "
        )
        self._curve_generation = None
        self._curve_last_id = 0
        self._curve_last_raw = None
        self._curve_series = {"H": [], "D": []}
        self._curve_lock = asyncio.Lock()

    def sample(self, at_ms=None):
        r = self.runtime
        if not getattr(r, "storage_can_open", True):
            # Leave an honest curve gap and reserve writes for financial events.
            self.error = "storage_pressure"
            return
        unpriced = [] if r.mode == "TEST" else None
        _, portfolio = portfolio_view(r, position_limit=0, unpriced=unpriced)
        total = portfolio["totalFunds"]
        unrealized = portfolio["unrealizedPnl"]
        # Unknown books/recovery must leave a gap, not zero or a stale valuation.
        valid = total is not None and unrealized is not None and not r.faulted
        if r.mode == "LIVE" and not r.client.ready:
            valid = False
        pnl = micros(portfolio["realizedPnl"]) + micros(unrealized) if valid else None
        gap = _gap_details(r, portfolio, unpriced) if not valid and unpriced is not None else None
        db = r.store.db
        # A failed insert must not leave an orphan diagnostic or a half sample.
        with r.store.transaction() if gap and not db.in_transaction else nullcontext():
            row = db.execute(
                "INSERT INTO equity_samples(generation,session,at_ms,pnl,total) VALUES(?,?,?,?,?)",
                (
                    r.store.generation,
                    self.session,
                    at_ms if at_ms is not None else time.time_ns() // 1_000_000,
                    pnl,
                    micros(total) if valid else None,
                ),
            )
            if gap:
                db.execute(
                    "INSERT INTO equity_gaps(sample_id,details) VALUES(?,?)",
                    (row.lastrowid, gap),
                )
        self.error = None

    async def run(self):
        while True:
            try:
                self.sample()
            except Exception as exc:
                # Analytics cannot turn a successful trading operation into a failure.
                # Expose failure and start a new curve segment when sampling resumes.
                self.error = type(exc).__name__
                self.session = str(uuid4())
            await asyncio.sleep(60)

    def view(self):
        if self._curve_lock.locked():
            raise ValueError("收益历史正在更新，请重新读取")
        r = self.runtime
        generation = r.store.generation
        self._set_generation(generation)

        # Read existing minute observations once, then only appended rows.
        rows = r.store.db.execute(
            self._select + "WHERE generation=? AND id>? ORDER BY id",
            (generation, self._curve_last_id),
        )
        for row in rows:
            self._apply_sample(row)
        return self._result(generation)

    def _set_generation(self, generation):
        if generation != self._curve_generation:
            self._curve_generation = generation
            self._curve_last_id = 0
            self._curve_last_raw = None
            self._curve_series = {"H": [], "D": []}

    def _apply_sample(self, row):
        row_id, session, at_ms, pnl, total, details = row
        valid = pnl is not None and total is not None
        gap = _read_gap(details) if not valid and details else None
        previous = self._curve_last_raw
        clock_gap = previous is not None and (
            session != previous[0] or not 0 < at_ms - previous[1] <= 90_000
        )
        for mode, interval in (("H", HOUR_MS), ("D", DAY_MS)):
            bucket = at_ms // interval
            series = self._curve_series[mode]
            if not series or series[-1]["bucket"] != bucket:
                breaks_boundary = previous is not None and (
                    clock_gap or not previous[2] or not valid
                )
                series.append(
                    {
                        "session": session,
                        "at": at_ms,
                        "pnl": None,
                        "total": None,
                        "bucket": bucket,
                        "breakBefore": breaks_boundary,
                        "incomplete": False,
                        "sampledFrom": at_ms,
                        "sampledThrough": at_ms,
                    }
                )
                if len(series) > MAX_CURVE_POINTS:
                    del series[0]
            point = series[-1]
            point["sampledThrough"] = at_ms
            point["incomplete"] |= not valid or clock_gap
            if self.runtime.mode == "TEST":
                point["sampleCount"] = point.get("sampleCount", 0) + 1
                point["missingCount"] = point.get("missingCount", 0) + int(not valid)
                # Describe the last contiguous, diagnosed span in this bucket
                # with its final observation. Never infer reasons for legacy NULLs.
                if gap:
                    last = point.get("gap")
                    continued = last and not clock_gap and not previous[2]
                    point["gap"] = gap | {
                        "from": last["from"] if continued else at_ms,
                        "through": at_ms,
                        "count": last["count"] + 1 if continued else 1,
                    }
                elif not valid or ("gap" in point and point["gap"]["through"] >= at_ms):
                    point.pop("gap", None)
            if valid:
                # A restart or clock reversal separates the representative points.
                # A missing minute inside this bucket only reduces its coverage.
                if point["session"] != session or (previous and at_ms <= previous[1]):
                    point["breakBefore"] = True
                point.update(session=session, at=at_ms, pnl=units(pnl), total=units(total))
        self._curve_last_raw = (session, at_ms, valid)
        self._curve_last_id = row_id

    def _result(self, generation):
        hourly = [_copy_point(point) for point in self._curve_series["H"]]
        daily = [_copy_point(point) for point in self._curve_series["D"]]
        return {
            "generation": generation,
            "sampleSeconds": 60,
            "error": self.error,
            "points": hourly,
            "series": {"H": hourly, "D": daily},
        }

    async def view_async(self):
        async with self._curve_lock:
            r = self.runtime
            generation = r.store.generation
            self._set_generation(generation)
            head = (
                r.store.db.execute(
                    "SELECT max(id) FROM equity_samples WHERE generation=?", (generation,)
                ).fetchone()[0]
                or 0
            )
            try:
                while self._curve_last_id < head:
                    rows = r.store.db.execute(
                        self._select + "WHERE generation=? AND id>? AND id<=? ORDER BY id LIMIT ?",
                        (generation, self._curve_last_id, head, CURVE_BATCH_ROWS),
                    ).fetchall()
                    for row in rows:
                        self._apply_sample(row)
                    if not rows:
                        self._curve_last_id = head
                    await asyncio.sleep(0)
                    if r.store._closed or generation != r.store.generation:
                        raise ValueError("收益历史构建期间账本已更改，请重新读取")
                return self._result(generation)
            except BaseException:
                self._curve_generation = None
                self._curve_last_id = 0
                self._curve_last_raw = None
                self._curve_series = {"H": [], "D": []}
                raise
