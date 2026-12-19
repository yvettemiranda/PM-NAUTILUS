"""Shared strategy, durable cycles, targets, stop observations and control."""

from dataclasses import asdict
from copy import deepcopy
from pathlib import Path
import sqlite3
from uuid import uuid4

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.currencies import pUSD
from nautilus_trader.model.enums import OmsType, OrderSide, TimeInForce
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientOrderId
from nautilus_trader.trading.strategy import Strategy

from .config import SCALE, Preferences, micros
from .execution import TestExecution
from .market_timing import HeldBookGaps
from .metadata_recovery import business_token_ids, check_metadata, check_pending_test_claim
from .order_terms import normalize_sell, OrderTermsError
from .order_planning import entry_order, exit_order
from .native import Native, instrument_id, make_instrument, quantity, price
from .rules import (
    StopLoss,
    arbitrate,
    meets_marketable_buy_minimum,
    preview,
    static_reason,
    cost,
    target_price,
)
from .store import Store

TERMINAL = {"OrderCanceled", "OrderRejected", "OrderDenied", "OrderExpired"}
_MISSING = object()
_EMPTY_REFRESH_STATE = ((), None)


class TokenRegistry(dict):
    """Metadata index maintained by the same mutations as the token mapping."""

    def __init__(self, *args, **kwargs):
        super().__init__()
        self._conditions = {}
        self.update(*args, **kwargs)

    def __setitem__(self, key, token):
        condition = token.condition_id
        if key in self:
            old = self[key]
            if old.condition_id != condition:
                self._remove_condition(key, old.condition_id)
        super().__setitem__(key, token)
        self._conditions.setdefault(condition, set()).add(key)

    def _remove_condition(self, key, condition):
        ids = self._conditions[condition]
        ids.remove(key)
        if not ids:
            del self._conditions[condition]

    def __delitem__(self, key):
        self._remove_condition(key, self[key].condition_id)
        super().__delitem__(key)

    def update(self, *args, **kwargs):
        for key, token in dict(*args, **kwargs).items():
            self[key] = token

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    def pop(self, key, default=_MISSING):
        if key not in self:
            if default is _MISSING:
                raise KeyError(key)
            return default
        token = self[key]
        del self[key]
        return token

    def popitem(self):
        if not self:
            raise KeyError("popitem(): dictionary is empty")
        key = next(reversed(self))
        return key, self.pop(key)

    def clear(self):
        super().clear()
        self._conditions.clear()

    def __ior__(self, other):
        self.update(other)
        return self

    def condition_token_ids(self, condition):
        return tuple(sorted(self._conditions.get(condition, ())))


class PMStrategy(Strategy):
    def __init__(self, owner):
        super().__init__(
            StrategyConfig(
                strategy_id="PM",
                order_id_tag="001",
                oms_type=OmsType.NETTING,
                use_uuid_client_order_ids=True,
            )
        )
        self.owner = owner

    def on_order_book_deltas(self, deltas):
        # All scheduling is indexed by instrument/token. No full-market iteration
        # is performed on a quote update.
        tid = self.owner.instrument_tokens.get(str(deltas.instrument_id))
        if tid is not None:
            self.owner.dirty.add(self.owner.cycle_id(self.owner.tokens[tid]))

    def on_order_filled(self, event):
        intent = self.owner.store.intent(event.client_order_id)
        if intent is not None:
            self.owner.dirty.add(intent["event_id"])
            return
        tid = self.owner.instrument_tokens.get(str(event.instrument_id))
        if tid is not None:
            self.owner.dirty.add(self.owner.cycle_id(self.owner.tokens[tid]))


class Runtime:
    # Candidate batching (0 = off: every quote evaluates its Event at once).
    # When set, Events without an open position are evaluated together at most
    # once per interval; Events holding a position (target sells, stop-loss)
    # are always evaluated on every quote. Books are updated on every quote
    # either way, so a batch always evaluates the latest depth.
    CANDIDATE_BATCH_NS = 0

    def __init__(
        self, path: str | Path, mode="TEST", clock=None, live_factory=None, storage_guard=None
    ):
        self.storage_guard = storage_guard
        # Observational public-market state, separate from durable ownership.
        # Missing books never erase a cycle, intent, native event or redemption right.
        self.market_availability = {}
        self.market_recovering = set()
        self.held_book_gaps = HeldBookGaps()
        self.store = Store(path, mode)
        self.mode = mode
        try:
            self.preferences = Preferences(**self.store.get("preferences"))
            self.business = self.store.get("business")
            self.tokens = TokenRegistry(self.store.tokens(active_only=True))
            check_metadata(self.store, self.business, self.tokens, restore=True)
            self.official_tags = set(self.store.get("official_tags", []))
        except BaseException:
            # No native engine or LIVE client may be created on a broken ledger.
            self.store.close()
            raise
        from .store import BookCache

        self.books = BookCache(self.store)
        self.monitored = set()
        self.events = {}
        self._eligibility_group_signature = None
        self._eligibility_group_events = None
        self._cycle_by_token = {
            cycle["token_id"]: key for key, cycle in self.business["cycles"].items()
        }
        self._cycle_scope_keys = {}
        self.instrument_tokens = {}
        self.dirty = set()
        self._candidate_backlog = set()
        self._candidate_flushed_at = None
        self.evaluations = {}
        self._preview_cache = {}
        self._preview_config = None
        self._time_sensitive_events = set()
        self._refresh_control = None
        self._refresh_events = {}
        self._terminal_events = set()
        self.replaying = False
        self.faulted = None
        self._start_epoch = 0
        self.native = Native(self, clock)
        self.strategy = PMStrategy(self)
        self.client = TestExecution(self) if mode == "TEST" else live_factory(self)
        if mode == "TEST":
            self.client.account()
        self.native.register(self.strategy, self.client)
        self.native.bus.subscribe("data.book.deltas.*", self.strategy.on_order_book_deltas)
        self.recover_projection()
        if mode == "TEST":
            self.client.account()
        self.refresh_eligibility()

    @property
    def now(self):
        return self.native.clock.timestamp_ns()

    @property
    def status(self):
        return self.store.get("status")

    @property
    def storage_can_open(self):
        return self.storage_guard is None or self.storage_guard.can_open

    def require_storage_safe(self):
        if self.storage_guard is not None:
            self.storage_guard.require_safe()

    def market_is_unavailable(self, token_id):
        if not self.market_availability:
            # The usual case; called for every outcome on every evaluation.
            return False
        direct = self.market_availability.get(token_id)
        if direct is not None and direct.get("status") == "UNAVAILABLE":
            return True
        token = self.tokens.get(token_id)
        # Trading flags apply to both outcomes of this exact market, never to
        # every market in the Event or a same-titled replacement market.
        return token is not None and any(
            state.get("status") == "UNAVAILABLE"
            and state.get("marketId") == token.market_id
            and state.get("conditionId") == token.condition_id
            for state in self.market_availability.values()
        )

    def market_can_trade(self, token_id):
        book = self.books.get(token_id)
        return (
            not self.market_is_unavailable(token_id)
            and token_id not in self.market_recovering
            and (book is None or not book.crossed())
        )

    def require_market_tradeable(self, token_id):
        if not self.market_can_trade(token_id):
            from .market_availability import MarketUnavailable

            raise MarketUnavailable("市场暂不可交易或盘口尚未恢复，不能提交新订单")

    def test_cash(self):
        initial = self.store.get("initial_capital")
        if getattr(self, "_cash_initial", None) != initial:
            self._cash_initial = initial
            self._cash_seq = 0
            self._cash_value = initial
        cash = self._cash_value
        for seq, e in self.store.events(self._cash_seq):
            if isinstance(e, OrderFilled):
                cash += e.info.get("pm_amount", 0) * (-1 if e.order_side == OrderSide.BUY else 1)
            self._cash_seq = seq
        self._cash_value = cash
        return cash

    def cash(self):
        account = self.native.cache.account(self.client.account_id)
        if account is None:
            return 0
        balance = account.balance_free(pUSD)
        return micros(balance.as_decimal()) if balance else 0

    def held_cash(self):
        reserved = sum(
            max(0, i["cash"] - i.get("spent", 0))
            for i in self.store.intents(active_only=True).values()
            if i["side"] == "BUY" and not i.get("terminal", False)
        )
        if self.mode == "LIVE":
            reserved += sum(
                e.info.get("pm_amount", 0)
                for _, e in self.store.events(self.store.get("cash_covered_seq", 0))
                if isinstance(e, OrderFilled) and e.order_side == OrderSide.BUY
            )
        return reserved

    def add_tokens(self, tokens, official_tags=None):
        # Stage only differences. A later duplicate must respect the identity
        # of earlier rows, but only its final state needs publishing.
        changed = {}
        for t in tokens:
            tid = t.token_id
            t.check_mode(self.mode)
            current = self.tokens.get(tid)
            t.check_update(changed.get(tid, current))
            if current is not t and current != t:
                changed[tid] = t
            elif tid in changed:
                del changed[tid]
        tags = self.official_tags if official_tags is None else set(official_tags)
        if changed or tags != self.official_tags:
            # Eviction from the registry does not retire a persisted identity.
            cold = (tid for tid in changed if tid not in self.tokens)
            with self.store.transaction():
                for tid, previous in self.store.tokens_by_id(cold):
                    changed[tid].check_update(previous)
                for t in changed.values():
                    self.store.save_token(t)
                if tags != self.official_tags:
                    self.store.put("official_tags", sorted(tags))

        # Only committed data may reach the condition index or Nautilus. A
        # native publication can have partial effects and cannot be rolled back.
        try:
            for tid, t in changed.items():
                self.tokens[tid] = t
            self.official_tags = tags
            for t in changed.values():
                self.dirty.add(self.cycle_id(t))
                if str(instrument_id(t)) in self.instrument_tokens:
                    self.native.data.process(make_instrument(t))
            self.refresh_eligibility()
        except BaseException as exc:
            self.faulted = self.faulted or f"合约元数据发布失败，等待重启: {type(exc).__name__}"
            self._start_epoch += 1
            self.store.put("status", "PAUSED")
            raise
        capture = getattr(self, "capture_observer", None)
        if capture is not None:
            capture.observe("sync", True, True, drain=False)

    def condition_token_ids(self, condition_id):
        return self.tokens.condition_token_ids(condition_id)

    def _new_cycle_id(self, token):
        if token.independent_market:
            return f"market:{token.market_id}"
        if self.preferences.cyclePerMarket and token.condition_id:
            return f"condition:{token.condition_id}"
        return token.event_id

    def cycle_id(self, token):
        """Use the persisted scope of a position until its cycle is released."""
        key = self._cycle_by_token.get(token.token_id)
        cycle = self.business["cycles"].get(key)
        if cycle and cycle["token_id"] == token.token_id:
            return key
        return self._new_cycle_id(token)

    def cycle_stopped(self, token):
        banned = self.business["banned"]
        return bool(banned) and (
            token.event_id in banned
            or f"market:{token.market_id}" in banned
            or f"condition:{token.condition_id}" in banned
        )

    def _remember_cycle_scope(self, token, key):
        for identity in (("event", token.event_id), ("condition", token.condition_id)):
            self._cycle_scope_keys.setdefault(identity, set()).add(key)

    def _cycle_scope_conflicts(self, token, key):
        condition_keys = self._cycle_scope_keys.get(("condition", token.condition_id), ())
        event_keys = self._cycle_scope_keys.get(("event", token.event_id), ())
        if not condition_keys and not event_keys:
            return False
        prefixes = ("market:", "condition:")
        # Preserve Event-to-Event behavior for the legacy mode. Only an
        # existing market scope can overlap a new unprefixed Event scope.
        other_keys = {
            other
            for other in condition_keys
            if key.startswith(prefixes) or other.startswith(prefixes)
        }
        # Ordinary Event and Condition scopes overlap during a setting
        # transition. Explicit independent markets have their own budgets.
        if key == token.event_id:
            other_keys.update(k for k in event_keys if k.startswith("condition:"))
        elif key.startswith("condition:") and token.event_id in event_keys:
            other_keys.add(token.event_id)
        other_keys.discard(key)
        if not other_keys:
            return False

        # The index may retain a key until the next eligibility refresh. Only
        # its current owner or active intent can block the buy. A reused Event
        # key might now belong to a different market than the index entry.
        def overlaps(other_key, token_id):
            other = self.tokens[token_id]
            event_overlaps = (key == token.event_id and other_key.startswith("condition:")) or (
                other_key == token.event_id and key.startswith("condition:")
            )
            return other.condition_id == token.condition_id or (
                event_overlaps and other.event_id == token.event_id
            )

        for other_key in other_keys:
            cycle = self.business["cycles"].get(other_key)
            if cycle and overlaps(other_key, cycle["token_id"]):
                return True
            if any(
                overlaps(other_key, intent["token_id"])
                for intent in self.active_intents(other_key).values()
            ):
                return True
        return False

    def cycle_buy_allowed(self, token, key):
        return (
            self.cycle_id(token) == key
            and not self.cycle_stopped(token)
            and not self._cycle_scope_conflicts(token, key)
        )

    def refresh_eligibility(self):
        now = self.now
        previous = self.events
        previous_signature = self._eligibility_group_signature
        previous_group_events = self._eligibility_group_events
        # Failed refreshes must never certify a partly updated grouping cache.
        self._eligibility_group_signature = None
        self._eligibility_group_events = None
        settled = set(self.business["settled"])
        eligible = set()
        reasons = {}
        by_protocol = {"v1": 0, "v2": 0}
        for tid, t, reason in self._eligibility_rows(self._eligibility_candidates(), now, reasons):
            if reason is None:
                if t.condition_id in settled:
                    reason = "SETTLED"
                elif self.market_is_unavailable(tid):
                    reason = "UNAVAILABLE"
            if reason is None:
                eligible.add(tid)
                by_protocol[t.protocol_version] += 1
            else:
                reasons[reason] = reasons.get(reason, 0) + 1
        self.eligibility_rejections = reasons
        self.eligible_by_protocol = by_protocol
        # Recheck each eligible token's current/persisted cycle scope on every
        # tick. Exact ordered inputs preserve both dict and member-set order;
        # set equality alone would not prove the same grouping construction.
        ordered = tuple(eligible)
        scopes = tuple(self.cycle_id(self.tokens[tid]) for tid in ordered)
        signature = ordered, scopes
        if previous is not previous_group_events or signature != previous_signature:
            events = {}
            for tid, eid in zip(ordered, scopes):
                group = events.get(eid)
                if group is None:
                    group = events[eid] = set()
                group.add(tid)
            self.events = events
        else:
            # Keep the original immutable evidence rather than retaining new
            # but equal market/condition scope strings on every control tick.
            signature = previous_signature
        self.monitored = set(eligible)
        for cycle in self.business["cycles"].values():
            self.monitored.add(cycle["token_id"])
        for eid in previous.keys() | self.events.keys():
            if previous.get(eid) != self.events.get(eid):
                self.dirty.add(eid)
        # Periodic control ticks still detect cash releases, completed/rejected
        # orders and eligibility time boundaries. Unchanged Events need no
        # repeated order preview; lifecycle ties retain their timed re-ranking.
        control = (
            self.preferences.model_dump_json(),
            self.status,
            self.storage_can_open,
            tuple(sorted(self.market_availability)),
            tuple(sorted(self.market_recovering)),
            self.cash(),
            self.held_cash(),
            tuple(self.business["banned"]),
            tuple(self.business["settled"]),
        )
        if control != self._refresh_control:
            self.dirty.update(self.events)
            self.dirty.update(self.business["cycles"])
            self._refresh_control = control
        self._cycle_scope_keys.clear()
        for key, cycle in self.business["cycles"].items():
            self._remember_cycle_scope(self.tokens[cycle["token_id"]], key)
        active = {}
        for oid, intent in self.store.intents(active_only=True).items():
            key = intent["event_id"]
            active.setdefault(key, []).append(oid)
            self._remember_cycle_scope(self.tokens[intent["token_id"]], key)
        states = {}
        for eid in self.events.keys() | self.business["cycles"].keys() | active.keys():
            cycle = self.business["cycles"].get(eid)
            if not cycle and eid not in active:
                states[eid] = _EMPTY_REFRESH_STATE
                continue
            states[eid] = (
                tuple(sorted(active.get(eid, []))),
                (
                    cycle["quantity"],
                    cycle["spent"],
                    cycle["budget"],
                    cycle["sold"],
                    tuple(sorted(cycle["stop"].items())),
                )
                if cycle
                else None,
            )
        for eid in states.keys() | self._refresh_events.keys():
            if states.get(eid) != self._refresh_events.get(eid):
                self.dirty.add(eid)
        self._refresh_events = states
        # An order can start and finish between two control samples. Remember
        # its committed terminal transition even when both samples see no active
        # order. Defer the retry to this tick to avoid a zero-fill dispatch loop.
        self.dirty.update(self._terminal_events)
        self._terminal_events.clear()
        self.dirty.update(self._time_sensitive_events & self.events.keys())
        self._eligibility_group_signature = signature
        self._eligibility_group_events = self.events

    def _eligibility_rows(self, candidates, now, reasons):
        for tid, token in candidates:
            yield tid, token, static_reason(token, self.preferences, now, self.official_tags)

    def _eligibility_candidates(self):
        """Tokens whose markets this account may monitor; every token here."""
        return self.tokens.items()

    def note_terminal(self, event_id, token=None):
        self._terminal_events.add(event_id)
        if token is not None and self._new_cycle_id(token) != event_id:
            # This release can unlock several groups under the current setting.
            self._refresh_control = None

    def release_unmonitored(self):
        # Called only after obsolete feed tasks have been cancelled and awaited.
        # Historical execution instruments stay available for native accounting.
        historical = self.store.historical_token_ids()
        for tid in self.books.keys() - self.monitored:
            del self.books[tid]
            self._preview_cache.pop(tid, None)
        # Purge is synchronous and touches only the native cache. Snapshot only
        # removals, preserving mapping order without copying every live pair.
        stale_instruments = [
            (iid, tid)
            for iid, tid in self.instrument_tokens.items()
            if tid not in self.monitored and tid not in historical
        ]
        # Every full subscription plan calls this for every account, several
        # times a second while a discovery scan is in flight. Collect only the
        # stale IDs from the live mapping: copying all (id, token) pairs first
        # allocated tens of thousands of tuples per call, which kept one server
        # core busy for minutes per scan (largely garbage collection). The same
        # tokens are removed in the same order.
        stale = [
            tid
            for tid, token in self.tokens.items()
            if not token.open and tid not in self.monitored and tid not in historical
        ]
        # A legacy business row may have no matching historical order. Only
        # check these extra owners when there is actually something to evict.
        if (stale_instruments or stale) and getattr(self, "business", None):
            historical.update(business_token_ids(self.business))
        for iid, tid in stale_instruments:
            if tid not in historical:
                self.native.cache.purge_instrument(instrument_id(self.tokens[tid]))
                del self.instrument_tokens[iid]
        for tid in stale:
            if tid not in historical:
                del self.tokens[tid]

    def book(self, token_id, bids, asks, timestamp=None, *, drain=True):
        b = self.books[token_id]
        shadow = self.shadow_depth(b)
        previous = (dict(b.bid.external), dict(b.ask.external)) if b.ready else None
        if not b.snapshot(bids, asks, self.now if timestamp is None else timestamp):
            return
        self.checkpoint_shadow(token_id, shadow)
        if self.held_book_gaps.pending:
            self.held_book_gaps.ready(token_id)
        self.native.feed(self.tokens[token_id], b, previous)
        self.dirty.add(self.cycle_id(self.tokens[token_id]))
        capture = getattr(self, "capture_observer", None)
        if capture is not None:
            capture.observe("book", token_id, b)
        if drain:
            self.drain()

    @staticmethod
    def shadow_depth(book):
        return dict(book.bid.consumed), dict(book.ask.consumed)

    def checkpoint_shadow(self, token_id, previous):
        # Public quotes can be reacquired; consumed TEST depth cannot. Persist
        # reductions immediately so a restart never resurrects consumed size.
        if previous != self.shadow_depth(self.books[token_id]):
            self.checkpoint_book(token_id)

    def checkpoint_book(self, token_id):
        try:
            self.store.save_book(token_id, self.books[token_id])
        except Exception as exc:
            self.faulted = f"book checkpoint: {type(exc).__name__}: {exc}"
            self.store.put("status", "PAUSED")
            raise

    def disconnect(self, token_ids):
        capture = getattr(self, "capture_observer", None)
        if capture is not None:
            token_ids = tuple(token_ids)
        for tid in token_ids:
            if tid in self.books:
                if tid in self._cycle_by_token and self.books[tid].ready:
                    self.held_book_gaps.lost(tid)
                self.books[tid].disconnect()
                self.dirty.add(self.cycle_id(self.tokens[tid]))
        if capture is not None:
            capture.observe("gap", token_ids)

    def recover_projection(self):
        # Rebuild missing application effects from committed native events.
        for seq, e in self.store.events(self.business["cursor"]):
            self.project(seq, e)
        # Unsigned initialized orders have no venue side effect in TEST. The native
        # journal replays fills before releasing their reservations.
        if self.mode == "TEST" or any(
            i["kind"] == "SETTLEMENT" for i in self.store.intents(active_only=True).values()
        ):
            for oid, i in self.store.intents(active_only=True).items():
                if self.mode != "TEST" and i["kind"] != "SETTLEMENT":
                    continue
                o = self.native.cache.order(ClientOrderId(oid))
                if o is None or o.is_closed:
                    i["terminal"] = True
                    self.store.save_intent(oid, i)
                elif not i.get("terminal"):
                    from nautilus_trader.model.enums import OrderStatus

                    if o.status == OrderStatus.INITIALIZED:
                        self.client.generate_order_denied(
                            o.strategy_id,
                            o.instrument_id,
                            o.client_order_id,
                            "重启恢复：未提交模拟订单",
                            self.now,
                        )
                    else:
                        TestExecution.cancel_order(
                            self.client,
                            type("Cancel", (), {"client_order_id": o.client_order_id})(),
                        )

    def on_native(self, event):
        if self.replaying:
            return
        intent = self.store.intent(getattr(event, "client_order_id", ""))
        if intent is None:
            return  # Never claim external/manual orders.
        if intent["generation"] != self.store.generation:
            return
        seq = self.store.journal(event)
        if seq > self.business["cursor"] and not self.faulted:
            # A durable event can precede its native delivery. Never let a later
            # cancellation advance the projection cursor over that saved fill.
            for pending_seq, pending_event in self.store.events(self.business["cursor"], until=seq):
                self.project(pending_seq, pending_event)

    def freeze_fill_rules(self, event):
        if isinstance(event, OrderFilled) and event.order_side == OrderSide.BUY:
            intent = self.store.intent(event.client_order_id)
            t = self.tokens[intent["token_id"]]
            event.info.setdefault(
                "pm_rules",
                {
                    "budget": self.preferences.budget,
                    "stop_enabled": self.preferences.stopLossEnabled,
                    "stop_multiplier": micros(self.preferences.stopLossMultiplier),
                    "target": target_price(
                        micros(event.last_px.as_decimal()), t.tick, self.preferences
                    ),
                },
            )

    def project(self, seq, event):
        intent = self.store.intent(getattr(event, "client_order_id", ""))
        if intent is None:
            return
        tid = intent["token_id"]
        t = self.tokens[tid]
        key = intent["event_id"]
        # Only this cycle can change in a synchronous native projection. Keep an
        # undo snapshot of those rows, rather than copying every historical claim.
        previous_cycle = deepcopy(self.business["cycles"].get(key))
        previous_targets = {
            target_id: deepcopy(value)
            for target_id, value in self.business["targets"].items()
            if value["event_id"] == key
        }
        previous_claim = deepcopy(self.business["claims"].get(t.condition_id))
        previous_scalars = {
            key: self.business[key] for key in ("cursor", "realized", "recovery_error")
        }
        banned_length = len(self.business["banned"])
        previous_book = (
            deepcopy(self.books[tid])
            if isinstance(event, OrderFilled)
            and self.mode == "TEST"
            and intent["kind"] != "SETTLEMENT"
            else None
        )
        try:
            self._project_transaction(seq, event, intent, t)
        except Exception as exc:
            if previous_cycle is None:
                self.business["cycles"].pop(key, None)
            else:
                self.business["cycles"][key] = previous_cycle
            for target_id in list(self.business["targets"]):
                if self.business["targets"][target_id]["event_id"] == key:
                    del self.business["targets"][target_id]
            self.business["targets"].update(previous_targets)
            if previous_claim is None:
                self.business["claims"].pop(t.condition_id, None)
            else:
                self.business["claims"][t.condition_id] = previous_claim
            self.business.update(previous_scalars)
            del self.business["banned"][banned_length:]
            if previous_book is not None:
                self.books[tid] = previous_book
            self.faulted = f"业务投影未提交，等待重启重放: {type(exc).__name__}"
            self.store.put("status", "PAUSED")
            raise

    def _project_transaction(self, seq, event, intent, t):
        was_terminal = intent.get("terminal", False)
        key = intent["event_id"]
        with self.store.transaction():
            if isinstance(event, OrderFilled):
                self.apply_fill(event, intent, t)
            if type(event).__name__ in TERMINAL:
                intent["terminal"] = True
            elif isinstance(event, OrderFilled):
                o = self.native.cache.order(event.client_order_id)
                intent["terminal"] = (
                    bool(intent.get("verified_terminal"))
                    if self.mode == "LIVE" and intent["kind"] != "SETTLEMENT"
                    else o.is_closed
                    if o
                    else False
                )
            self.store.save_intent(event.client_order_id, intent)
            self.business["cursor"] = seq
            self.release_cycle(key)
            self.store.save_business_event(self.business, key, t.condition_id)
        if key in self.business["cycles"]:
            self._cycle_by_token[t.token_id] = key
            self._remember_cycle_scope(t, key)
        elif self._cycle_by_token.get(t.token_id) == key:
            del self._cycle_by_token[t.token_id]
            self.held_book_gaps.release(t.token_id)
        if intent.get("terminal") and not was_terminal:
            self.note_terminal(key, t)

    def apply_fill(self, e, intent, t):
        info = e.info or {}
        qty = micros(e.last_qty.as_decimal())
        p = micros(e.last_px.as_decimal())
        gross = info.get("pm_gross", qty)
        amount = info.get(
            "pm_amount",
            cost(p, qty)
            + (
                micros(e.commission.as_decimal())
                if e.order_side == OrderSide.BUY
                else -micros(e.commission.as_decimal())
            ),
        )
        cycles = self.business["cycles"]
        targets = self.business["targets"]
        cycle_key = intent["event_id"]
        cycle = cycles.get(cycle_key)
        if e.order_side == OrderSide.BUY:
            frozen = info.get("pm_rules", {})
            if cycle is None:
                cycle = {
                    "id": str(e.trade_id),
                    "token_id": t.token_id,
                    "budget": frozen.get("budget", self.preferences.budget),
                    "spent": 0,
                    "quantity": 0,
                    "cost": 0,
                    "sold": False,
                    "stop": asdict(
                        StopLoss(
                            frozen.get("stop_enabled", self.preferences.stopLossEnabled),
                            frozen.get(
                                "stop_multiplier", micros(self.preferences.stopLossMultiplier)
                            ),
                        )
                    ),
                }
                cycles[cycle_key] = cycle
            if cycle["token_id"] != t.token_id:
                raise ValueError("同周期出现兄弟成交冲突")
            cycle["spent"] += amount
            cycle["quantity"] += qty
            cycle["cost"] += amount
            intent["spent"] = intent.get("spent", 0) + amount
            if cycle["spent"] > cycle["budget"]:
                # Preserve the confirmed venue fill even if external fee terms
                # changed after signing. The breached budget must stop new buys,
                # not make the business projection permanently unreplayable.
                self.business["recovery_error"] = "实际含费支出超过冻结预算，需核对账户后处理"
                self.store.put("status", "PAUSED")
            stop = StopLoss(**cycle["stop"])
            stop.add(p, gross)
            cycle["stop"] = asdict(stop)
            key = f"{e.client_order_id}:{e.trade_id}"
            targets[key] = {
                "id": key,
                "event_id": cycle_key,
                "token_id": t.token_id,
                "price": frozen.get("target", target_price(p, t.tick, self.preferences)),
                "qty": qty,
                "created": e.ts_event,
            }
        else:
            if cycle is None or cycle["token_id"] != t.token_id or qty > cycle["quantity"]:
                raise ValueError("卖出超过本程序仓位")
            allocated_cost = (
                cycle["cost"]
                if qty == cycle["quantity"]
                else cycle["cost"] * qty // cycle["quantity"]
            )
            cycle["quantity"] -= qty
            cycle["cost"] -= allocated_cost
            cycle["sold"] = True
            self.business["realized"] += amount - allocated_cost
            if intent["kind"] == "SETTLEMENT":
                claim = self.business["claims"][t.condition_id]
                claim["state"] = "CREDITED"
                claim["credited_event"] = str(e.trade_id)
            remain = qty
            ids = intent.get("targets", list(targets))
            for key in ids:
                target = targets.get(key)
                if target is None or target["event_id"] != cycle_key:
                    continue
                used = min(remain, target["qty"])
                target["qty"] -= used
                remain -= used
                if target["qty"] == 0:
                    del targets[key]
                if not remain:
                    break
        if self.mode == "TEST" and intent["kind"] != "SETTLEMENT":
            b = self.books[t.token_id]
            (b.ask if e.order_side == OrderSide.BUY else b.bid).consume(p, gross)
            self.store.save_book(t.token_id, b)
        self.dirty.add(cycle_key)

    def release_cycle(self, eid):
        cycle = self.business["cycles"].get(eid)
        if cycle is None or cycle["quantity"]:
            return
        active = bool(self.active_intents(eid))
        if active:
            return
        if cycle["stop"]["state"] == "EXITING" and eid not in self.business["banned"]:
            self.business["banned"].append(eid)
        self.business["cycles"].pop(eid, None)
        self.business["targets"] = {
            k: v for k, v in self.business["targets"].items() if v["event_id"] != eid
        }

    def active_intents(self, eid):
        return self.store.intents(active_only=True, event_id=eid)

    def _observe_exit(self, eid, cycle, b, dispatch):
        """Only the dispatch pass may persist a stop or cancel existing buys."""
        stop = StopLoss(**cycle["stop"])
        available_bids = b.bid.available() if self.mode == "TEST" else list(b.bid.external.items())
        # Disabled stops cannot change on a quote. Keep legacy partial rows
        # on the normalization path and never bypass a pending forced exit.
        if (
            self.mode == "TEST"
            and not stop.enabled
            and stop.state == "WATCHING"
            and vars(stop) == cycle["stop"]
        ):
            if dispatch:
                cycle["stop"] = vars(stop).copy()
            return stop, available_bids
        bid = max((p for p, q in available_bids if q), default=None)
        stop.observe(bid, b.bid.version, self.now, b.ready)
        if not dispatch:
            return stop, available_bids
        observed = asdict(stop)
        stop_changed = cycle["stop"] != observed
        cycle["stop"] = observed
        if stop.state == "EXITING":
            if eid not in self.business["banned"]:
                self.business["banned"].append(eid)
            self.cancel_buys(eid)
            self.business["targets"] = {
                k: v for k, v in self.business["targets"].items() if v["event_id"] != eid
            }
        if stop_changed or stop.state == "EXITING":
            self.store.save_business_event(self.business, eid)
        return stop, available_bids

    def _preview_config_key(self):
        preferences = self.preferences
        if self.mode != "TEST" or type(preferences) is not Preferences:
            return preferences.model_dump_json()
        # Validated assignment replaces the field mapping. Also compare a
        # detached copy so list edits in place invalidate the key immediately.
        # Cache only the serialization, never cash, eligibility or order state.
        fields = vars(preferences)
        cached = self._preview_config
        if cached is not None and cached[0] is fields and cached[1] == fields:
            return cached[2]
        key = preferences.model_dump_json()
        self._preview_config = fields, deepcopy(fields), key
        return key

    def _buy_candidate(self, eid, ids, cash, budget):
        opportunities = []
        config_key = self._preview_config_key()
        for tid in ids:
            t = self.tokens[tid]
            b = self.books[tid]
            if (
                not self.market_can_trade(tid)
                or not b.ready
                or getattr(b, "replay_invalid_grid", False)
                or self.cycle_stopped(t)
                or static_reason(t, self.preferences, self.now, self.official_tags)
            ):
                continue
            cache_key = (
                t,
                config_key,
                id(b),
                b.revision,
                tuple(sorted(b.bid.consumed.items())),
                tuple(sorted(b.ask.consumed.items())),
                cash,
                budget,
            )
            cached = self._preview_cache.get(tid)
            if cached is not None and cached[0] == cache_key:
                p = cached[1]
            else:
                # quote_reason checks missing sides first, then the price
                # window. With both sides present and no TEST shadow, a public
                # Ask above the cap cannot yield a preview at any depth.
                counts = getattr(self, "quote_counts", None)
                if (
                    self.mode == "TEST"
                    and not b.bid.consumed
                    and not b.ask.consumed
                    and any(b.ask.external.values())
                    and any(b.bid.external.values())
                    and min(b.ask.external) > self.preferences.max_price
                ):
                    if counts is not None:
                        counts["ASK_ABOVE_MAX"] = counts.get("ASK_ABOVE_MAX", 0) + 1
                    self._preview_cache[tid] = cache_key, None
                    continue
                if self.mode == "TEST":
                    bid = b.bid.available()
                    ask = b.ask.available()
                    if self.preferences.buyBestLevelOnly and not b.available_best_ask():
                        ask = []
                else:
                    bid = list(b.bid.external.items())
                    ask = list(b.ask.external.items())
                p = preview(
                    t,
                    self.preferences,
                    bid,
                    ask,
                    cash,
                    budget,
                    quote_counts=counts,
                )
                self._preview_cache[tid] = cache_key, p
            # The single BUY decision point for TEST and LIVE: never plan an
            # order the CLOB would reject for being under its $1 minimum.
            if p and meets_marketable_buy_minimum(p, cash):
                opportunities.append(p)
        scope = self.cycle_id if eid.startswith(("market:", "condition:")) else None
        winner = arbitrate(opportunities, self.preferences, self.now, cycle_id=scope)
        if winner and not self.cycle_buy_allowed(winner.token, eid):
            return
        if winner:
            # Only the lifecycle part of the rank changes without new quotes.
            # Keep the periodic re-ranking where tied primary criteria permit
            # different market durations to exchange priority over time.
            primary = winner.rank(self.preferences, self.now)[:5]
            tied = [p for p in opportunities if p.rank(self.preferences, self.now)[:5] == primary]
            if len({(p.token.opened_ns, p.token.ends_ns) for p in tied}) > 1:
                self._time_sensitive_events.add(eid)

        return winner

    def _dispatch_plan(self, plan):
        # Never await or retain a plan here: later candidates must see every
        # reservation and fill made by the earlier candidates in this pass.
        return self.submit(
            plan.token,
            plan.side,
            plan.quantity,
            plan.limit,
            cash=plan.cash,
            kind=plan.kind,
            targets=list(plan.targets),
            execution_limit=plan.execution_limit,
        )

    def evaluate(self, eid, dispatch=True):
        self._time_sensitive_events.discard(eid)
        self.evaluations[eid] = "NO_WINNER", None
        cycle = self.business["cycles"].get(eid)
        ids = self.events.get(eid, set())
        active = self.active_intents(eid)
        if cycle:
            t = self.tokens[cycle["token_id"]]
            b = self.books[t.token_id]
            if t.condition_id in self.business["settled"] or not self.market_can_trade(t.token_id):
                return
            stop, bids = self._observe_exit(eid, cycle, b, dispatch)
            if b.ready and not any(i["side"] == "SELL" for i in active.values()):
                plan = exit_order(
                    t,
                    bids,
                    stopping=stop.state == "EXITING",
                    quantity=cycle["quantity"],
                    targets=(v for v in self.business["targets"].values() if v["event_id"] == eid),
                )
                if plan is not None:
                    if dispatch:
                        self._dispatch_plan(plan)
                    return
            if cycle["sold"] or stop.state in ("ARMED", "EXITING", "STOPPED"):
                return
            ids = {t.token_id} if t.token_id in self.events.get(eid, set()) else set()
        elif any(
            not self.books[tid].ready or tid in self.market_recovering
            for tid in ids
            if not self.market_is_unavailable(tid)
        ):
            self.evaluations[eid] = "INCOMPLETE", None
            return
        if eid in self.business["banned"] or active:
            return
        budget = cycle["budget"] if cycle else self.preferences.budget
        cash = self.cash() - self.held_cash()
        if not cycle and cash < budget:
            return
        available = min(cash, budget - (cycle["spent"] if cycle else 0))
        winner = self._buy_candidate(eid, ids, available, budget)
        if not winner:
            return
        self.evaluations[eid] = "READY", winner
        if (
            dispatch
            and self.status == "RUNNING"
            and self.storage_can_open
            and self.market_can_trade(winner.token.token_id)
        ):
            self._dispatch_plan(entry_order(winner, self.preferences.max_price, available))

    def drain(self):
        if self.faulted:
            return
        # One pass plus exits created by fills. Do not turn zero-time liquidity into
        # an unbounded new-cycle loop. A later event/control tick permits re-entry.
        pending = self.dirty
        self.dirty = set()
        if self.CANDIDATE_BATCH_NS:
            pending = self._batch_candidates(pending)
        if len(pending) > 1:
            # Current readiness must be established before cross-Event cash
            # allocation. Preview pass has no order, stop, budget or journal
            # side effects.
            for eid in pending:
                self.evaluate(eid, dispatch=False)

            def key(eid):
                ready = self.evaluations.get(eid, ("NO_WINNER", None))[0] == "READY"
                ts = [self.tokens[x] for x in self.events.get(eid, set())]
                progress = min((t.progress(self.now) for t in ts), default=0)
                return (
                    not ready,
                    progress * (1 if self.preferences.candidateSortDirection == "ASC" else -1),
                    eid,
                )

            order = sorted(pending, key=key)
        else:
            # One Event has no cross-Event ordering or cash allocation. Its
            # side-effect-free preview would only repeat the dispatch pass's
            # identical reads, so the dispatch evaluation runs alone.
            order = list(pending)
        for eid in order:
            self.evaluate(eid)
        exits = [eid for eid in self.dirty if eid in self.business["cycles"]]
        self.dirty = set()
        for eid in exits:
            self.evaluate(eid)

    def _batch_candidates(self, pending):
        cycles = self.business["cycles"]
        held = {eid for eid in pending if eid in cycles}
        self._candidate_backlog.update(pending - held)
        now = self.now
        if (
            self._candidate_flushed_at is None
            or now - self._candidate_flushed_at >= self.CANDIDATE_BATCH_NS
            or now < self._candidate_flushed_at
        ):
            held.update(self._candidate_backlog)
            self._candidate_backlog = set()
            self._candidate_flushed_at = now
        return held

    def submit(
        self, t, side, qty, limit, cash=0, kind="TARGET", targets=None, execution_limit=None
    ):
        t.check_mode(self.mode)
        if self.faulted:
            return None
        # Preserve emergency headroom for existing rights and confirmations.
        # A deferred BUY must not create an intent, checkpoint, or native order.
        if side == "BUY" and not self.storage_can_open:
            return None
        if (kind != "SETTLEMENT" or side != "SELL") and not self.market_can_trade(t.token_id):
            return None
        cycle_key = self.cycle_id(t)
        if self.mode == "LIVE" and (kind != "SETTLEMENT" or side != "SELL"):
            defer = getattr(self.client, "defer_until_reconciled", None)
            if defer is not None and defer(cycle_key):
                return None
        if side == "BUY" and self._cycle_scope_conflicts(t, cycle_key):
            return None
        terms = None
        if side == "SELL" and kind != "SETTLEMENT":
            try:
                terms = normalize_sell(qty, limit, t.tick, t.min_size)
            except OrderTermsError:
                return None  # Unsellable tails remain owned for eventual redemption.
        self.native.ensure_instrument(t)
        if self.mode == "TEST" and kind != "SETTLEMENT":
            # Write the pre-fill depth BEFORE any intent/native fill can commit.
            # Projection still persists consumption atomically with business state.
            self.checkpoint_book(t.token_id)
        if side == "BUY":
            kind = "BUY"
        oid = ClientOrderId(f"PM-{self.mode}-{uuid4().hex}")
        intent = {
            # Keep the existing indexed column as the persisted cycle identity.
            # Original Gamma identities live on the token metadata.
            "event_id": cycle_key,
            "token_id": t.token_id,
            "side": side,
            "cash": cash,
            "spent": 0,
            "quantity": qty,
            "limit": limit,
            "execution_limit": execution_limit if side == "BUY" and execution_limit else limit,
            "kind": kind,
            "targets": targets or [],
            "generation": self.store.generation,
            "created": self.now,
            "terminal": False,
            "fees": asdict(t.fees),
        }
        if side == "BUY":
            order = self.strategy.order_factory.market(
                instrument_id(t),
                OrderSide.BUY,
                quantity(cash),
                quote_quantity=True,
                time_in_force=TimeInForce.IOC,
                client_order_id=oid,
            )
        else:
            order = self.strategy.order_factory.limit(
                instrument_id(t),
                OrderSide.SELL,
                quantity(terms.quantity if terms else qty),
                price(terms.limit if terms else max(1, limit)),
                time_in_force=TimeInForce.IOC,
                client_order_id=oid,
            )
        self.store.save_intent(oid, intent)
        self._remember_cycle_scope(t, cycle_key)
        self.store.journal(order.init_event)
        self.strategy.submit_order(order)
        return str(oid)

    def settlement_fill(self, claim):
        if claim["state"] == "CREDITED" or self.active_intents(claim["event_id"]):
            return
        t = self.tokens[claim["token_id"]]
        if self.mode == "TEST":
            if claim["state"] != "CONFIRMED":
                raise ValueError("模拟结算权利尚未确认")
            check_pending_test_claim(self.business, t, claim, self.store.generation)
        self.submit(
            t, "SELL", claim["rights"][t.token_id], claim["payouts"][t.token_id], kind="SETTLEMENT"
        )

    def cancel_buys(self, eid=None):
        count = 0
        for oid, intent in self.store.intents(active_only=True, event_id=eid).items():
            if (
                intent["side"] == "BUY"
                and not intent.get("terminal", False)
                and (eid is None or intent["event_id"] == eid)
            ):
                order = self.native.cache.order(ClientOrderId(oid))
                if order and not order.is_closed:
                    self.strategy.cancel_order(order)
                    count += 1
        return count

    def _check_start_readiness(self):
        if (guard := getattr(self, "application_start_guard", None)) is not None:
            guard()
        guard = getattr(self, "storage_guard", None)
        if guard is not None:
            guard.require_safe()
        if self.mode == "LIVE" and not self.client.ready:
            raise ValueError("LIVE 尚未完成实际账户核对")
        if self.mode == "LIVE" and not self.client.open_orders_clear:
            raise ValueError("LIVE 账户开放挂单核对未通过")

    def _finish_start(self, result):
        if not result["ok"]:
            raise ValueError("账本核对失败，不能启动: " + ", ".join(result["errors"]))
        self._start_epoch += 1
        self.store.put("status", "RUNNING")
        self._candidate_flushed_at = None  # START evaluates every candidate at once.
        self.refresh_eligibility()
        capture = getattr(self, "capture_observer", None)
        if capture is not None:
            capture.observe("sync", True)
        self.drain()

    def start(self):
        self._check_start_readiness()
        self._finish_start(self.validate())

    async def start_async(self):
        epoch = self._start_epoch
        if self.storage_guard is not None:
            await self.storage_guard.refresh()
        if epoch != self._start_epoch:
            raise ValueError("启动核对期间状态已更改，请重新点击 START")
        self._check_start_readiness()
        result = await self.validate_async()
        if epoch != self._start_epoch:
            raise ValueError("启动核对期间状态已更改，请重新点击 START")
        # validate_async has re-read business/native state on this owner loop;
        # recheck live readiness and enter RUNNING without another await.
        self._check_start_readiness()
        self._finish_start(result)

    def defer_native_quote(self, token):
        """Whether this public quote may skip the Nautilus book copy for now.

        LIVE never defers. The Python books, TEST shadow depth and scheduling
        are always updated by the caller regardless.
        """
        return False

    def pause(self):
        self._start_epoch += 1
        self.store.put("status", "PAUSED")
        self.cancel_buys()
        capture = getattr(self, "capture_observer", None)
        if capture is not None:
            capture.observe("stop")

    def update_preferences(self, changes, capital=None):
        if self.faulted:
            raise ValueError(self.faulted)
        new = Preferences(**(self.preferences.model_dump() | changes))
        if new.budget < self.preferences.budget and any(
            i["side"] == "BUY"
            and not i.get("terminal")
            and i["event_id"] not in self.business["cycles"]
            for i in self.store.intents(active_only=True).values()
        ):
            raise ValueError("在途首笔买单尚未确认，需等待终态后再降低每轮金额")
        initial = self.store.get("initial_capital")
        if capital is not None:
            if self.mode != "TEST":
                raise ValueError("LIVE使用实际余额，不接受模拟初始资金")
            capital = micros(capital)
            if not 0 < capital <= 1_000_000 * SCALE:
                raise ValueError("初始资金无效")
            if capital != initial and (self.status != "PAUSED" or self.store.has_history()):
                raise ValueError("仅暂停且无交易历史时可改初始资金")
            initial = capital
        if self.mode == "TEST" and new.budget > initial:
            raise ValueError("每轮金额不得超过总模拟资金")
        with self.store.transaction():
            self.store.put("preferences", new.storage())
            if self.mode == "TEST":
                self.store.put("initial_capital", initial)
        self.preferences = new
        count = self.cancel_buys()
        self.refresh_eligibility()
        if self.mode == "TEST":
            self.client.account()
        capture = getattr(self, "capture_observer", None)
        if capture is not None:
            capture.observe("sync", True)
        self.drain()
        return count

    def validate(self):
        return self._validate(self.store.check_integrity(self.store.db))

    async def validate_async(self):
        generation = self.store.generation
        try:
            integrity = await self.store.integrity_check_async()
        except sqlite3.Error:
            integrity = False
        if self.store._closed or generation != self.store.generation:
            raise ValueError("账本校验期间状态已更改，请重新核对")
        # Re-read current quantities, budgets, targets and cash after the worker
        # finishes. No native cache or mutable business object crosses threads.
        return self._validate(integrity)

    def _validate(self, integrity):
        errors = []
        settled = set(self.business["settled"])
        if self.faulted:
            errors.append(self.faulted)
        if self.business.get("recovery_error"):
            errors.append(self.business["recovery_error"])
        if not integrity:
            errors.append("SQLite integrity")
        try:
            check_metadata(self.store, self.business, self.tokens)
        except (ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            errors.append(f"合约元数据核对失败: {exc}")
            return {"ok": False, "errors": errors, "mode": self.mode}
        for eid, c in self.business["cycles"].items():
            t = self.tokens[c["token_id"]]
            positions = self.native.cache.positions_open(instrument_id=instrument_id(t))
            native = sum(micros(p.quantity.as_decimal()) for p in positions)
            if native != c["quantity"]:
                errors.append(f"{eid}:框架与周期数量不一致")
            if c["spent"] > c["budget"] or c["cost"] < 0:
                errors.append(f"{eid}:预算/成本不一致")
            target_qty = sum(
                x["qty"] for x in self.business["targets"].values() if x["event_id"] == eid
            )
            if (
                t.condition_id not in settled
                and c["stop"]["state"] not in ("EXITING", "STOPPED")
                and target_qty != c["quantity"]
            ):
                errors.append(f"{eid}:目标覆盖不一致")
        cycle_instruments = {
            str(instrument_id(self.tokens[c["token_id"]])) for c in self.business["cycles"].values()
        }
        for position in self.native.cache.positions_open():
            if str(position.instrument_id) not in cycle_instruments:
                errors.append(f"{position.instrument_id}:框架持仓缺少业务周期")
        if self.mode == "TEST" and self.test_cash() < 0:
            errors.append("模拟现金为负")
        if self.mode == "TEST" and self.test_cash() != self.cash():
            errors.append("模拟现金与原生成交事件不一致")
        if self.held_cash() > self.cash():
            errors.append("在途现金占用超过可用余额")
        return {"ok": not errors, "errors": errors, "mode": self.mode}

    def close(self):
        self.pause()
        self.native.stop()
        self.store.close()
