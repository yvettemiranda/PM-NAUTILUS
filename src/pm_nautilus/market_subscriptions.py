"""Plan public socket membership independently of account and order state."""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import dataclass

GROUP_SIZE = 200


def _group_count(size):
    return (size + GROUP_SIZE - 1) // GROUP_SIZE


def _fill(groups, additions):
    """Fill stable slots in order, visiting each addition once."""
    offset = 0
    for ids in groups:
        if offset == len(additions):
            break
        batch = additions[offset : offset + GROUP_SIZE - len(ids)]
        ids.update(batch)
        offset += len(batch)


def plan_groups(current, desired, *, protected=None, unsupported=(), unavailable=(), fresh=()):
    """Return retained slots and new groups, without changing active membership.

    Standalone slots traditionally use the tuple of subscribed IDs as their
    key. Shared slots have stable names and support arbitrary in-place edits.
    An unchanged consumer protects the entire socket containing its books.
    """
    retained = {}
    repack = False
    for group, old in current.items():
        keep = old & desired
        removed = old - keep
        if protected is None:
            if removed and removed.isdisjoint(unavailable) and removed.isdisjoint(unsupported):
                continue
        elif removed.difference(unsupported):
            repack = True
        if keep:
            retained[group] = keep

    minimum = _group_count(len(desired))
    missing = desired.difference(*retained.values())
    if protected is None:
        # Only reopens reuse standalone slots. Compact excess fragments, but
        # never reconnect complete groups just to fit a new market.
        _fill(retained.values(), sorted(missing.intersection(fresh)))
        remaining = len(desired) - sum(map(len, retained.values()))
        if len(retained) + _group_count(remaining) > minimum + 1:
            retained = {g: ids for g, ids in retained.items() if len(ids) == GROUP_SIZE}
    else:
        if repack and len(retained) > minimum:
            order = sorted(retained, key=lambda g: (-len(retained[g]), g))
            fixed = [g for g in order if retained[g] & protected]
            movable = [g for g in order if not retained[g] & protected]
            count = max(0, minimum - len(fixed))
            destinations = [retained[g] for g in fixed + movable[:count]]
            moving = [tid for g in movable[count:] for tid in sorted(retained.pop(g))]
            _fill(destinations, moving)
        _fill(retained.values(), sorted(missing))

    additions = sorted(desired.difference(*retained.values()))
    new = [tuple(additions[i : i + GROUP_SIZE]) for i in range(0, len(additions), GROUP_SIZE)]
    return retained, new


class BaselineRequests:
    """Snapshot each account's pending requests before the first control write."""

    def __init__(self, consumers):
        self.ids = set()
        self._requests = {}
        for service, ids in consumers:
            pending = service._availability_subscribe_pending.intersection(ids)
            if pending:
                self._requests[service] = {
                    tid: service._availability_fresh_requested_at.get(tid) for tid in pending
                }
                self.ids.update(pending)

    def sent(self, subscribed):
        # A fresh request made during the write still needs its own baseline.
        # This acknowledges the write only. Trading still requires a new book.
        for service, pending in self._requests.items():
            for tid in pending.keys() & subscribed:
                if service._availability_fresh_requested_at.get(tid) == pending[tid]:
                    service._availability_subscribe_pending.discard(tid)


async def send_initial(owner, group, ws, timeout):
    """A new socket's initial subscription also covers outstanding reopens."""

    def waiting():
        members = owner.subscription_members(group)
        return (
            s
            for s in owner.baseline_recovery_services()
            if not s.closed and not s._availability_subscribe_pending.isdisjoint(members)
        )

    # Do not serialize ordinary socket startup. When reopening a market, let
    # the initial write consume its request before another plan can send it.
    async with owner.subscription_lock if any(waiting()) else nullcontext():
        owner.socket_opened(group, ws)
        ids = owner.subscription_ids(group)
        requests = BaselineRequests(
            (s, owner.consumer_subscription_ids(s).intersection(ids)) for s in waiting()
        )
        async with asyncio.timeout(timeout):
            await ws.send(
                json.dumps(
                    {"assets_ids": list(ids), "type": "market", "custom_feature_enabled": True}
                )
            )
        if owner.sockets.get(group) is ws:
            requests.sent(ids)


@dataclass
class SubscriptionUpdate:
    """One bounded pair of control writes. Keep only unfinished operations."""

    remove: set[str]
    add: set[str]
    # During a membership change only continuous subscriptions may publish.
    # A refresh of an existing asset must not interrupt other consumers.
    receiving: set[str] | None = None

    async def send(self, ws, timeout, *, still_current=None):
        async with asyncio.timeout(timeout):
            if self.remove:
                await ws.send(
                    json.dumps({"operation": "unsubscribe", "assets_ids": sorted(self.remove)})
                )
                self.remove = set()
            if self.add and (still_current is None or still_current()):
                await ws.send(
                    json.dumps({"operation": "subscribe", "assets_ids": sorted(self.add)})
                )
                self.add = set()


async def _send_update(owner, group, ws, update, requests, timeout):
    """Leave missing baselines blocked and retry on the next control pass."""
    if owner.sockets.get(group) is not ws:
        return
    subscribed = update.add
    try:
        await update.send(ws, timeout, still_current=lambda: owner.sockets.get(group) is ws)
    except Exception:
        # The socket owner still handles transport loss. A failed incremental
        # edit on a healthy socket must not disconnect unrelated books.
        owner.feed.counts["subscriptionSendFailures"] += 1
        return
    if owner.sockets.get(group) is not ws:
        return
    owner._subscription_retries.pop(group, None)
    requests.sent(subscribed)


async def sync_groups(owner, desired, consumers, timeout, *, protected=None):
    """Apply a subscription plan under the owner's subscription lock."""
    current = {
        g: owner.active_groups[g] if g in owner.active_groups else set(g) for g in owner.tasks
    }
    retained, new = plan_groups(
        current,
        desired,
        protected=protected,
        unsupported=owner.unsupported_ticks,
        unavailable=getattr(owner.runtime, "market_availability", ()),
        fresh=owner._availability_fresh_pending,
    )
    retiring = current.keys() - retained.keys()
    if retiring:
        # Detach all old owners and revoke moved books before yielding. Close
        # empty slots concurrently, including on cancellation.
        moving = desired.intersection(set().union(*(current[g] for g in retiring)))
        if moving:
            owner.runtime.disconnect(moving)
        tasks = []
        for group in retiring:
            if protected is None:
                owner.active_groups[group] = set()
            else:
                owner.active_groups.pop(group, None)
            task = owner.tasks.pop(group)
            task.cancel()
            tasks.append(task)
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for group in retiring:
                owner.active_groups.pop(group, None)
                owner.streams.pop(group, None)
                owner.socket_closed(group)
        if owner.closed:
            return

    # Combine the regular membership edit and all consumers' baseline requests
    # before sending. A consumer can reopen on a still-subscribed shared asset.
    requests = BaselineRequests(consumers.items())

    sends = []
    for group, active in retained.items():
        old = current[group]
        removed, added = old - active, active - old
        owner.active_groups[group] = active
        if protected is None and (removed or added):
            owner.runtime.disconnect(removed | added)
        elif added:
            # Cancellation can skip the previous plan's release_unmonitored.
            # Never copy such an old source baseline to a rejoining account.
            stale = {tid for tid in added if getattr(owner.runtime.books.get(tid), "ready", False)}
            if stale:
                owner.runtime.disconnect(stale)
        if added:
            owner.stream_state(group, "AWAITING_BOOKS", owner.streams.get(group, {}).get("error"))
        ws = owner.sockets.get(group)
        retry = owner._subscription_retries.pop(group, None)
        if ws is None:
            continue  # Initial subscription includes all current members.
        if retry and retry[0] is ws:
            previous = retry[1]
            removed.update(previous.remove - active)
            if previous.receiving is not None:
                # A delayed snapshot cannot acknowledge an unfinished write.
                added.update(active - previous.receiving)
        receiving = active - added if added else None
        added.update(requests.ids & active)
        if removed or added:
            update = SubscriptionUpdate(removed, added, receiving)
            owner._subscription_retries[group] = (ws, update)
            sends.append((group, ws, update))
    if sends:
        # One slow socket must not multiply the timeout by the group count.
        await asyncio.gather(
            *(
                _send_update(owner, group, ws, update, requests, timeout)
                for group, ws, update in sends
            )
        )
        if owner.closed:
            return
    for ids in new:
        group = ids
        if protected is not None:
            owner._next_group += 1
            group = (f"public-{owner._next_group}",)
        owner.active_groups[group] = set(ids)
        owner.tasks[group] = asyncio.create_task(owner.socket(group))
