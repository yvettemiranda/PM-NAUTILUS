"""Resolve only contract identities required to recover an account."""

from operator import attrgetter


# Venue terms such as minimum size and tick can change independently of the
# immutable identity needed to replay orders and locate a settlement claim.
_identity = attrgetter("token_id", "condition_id", "market_id", "direction", "protocol_version")


def business_token_ids(business):
    """Include owned rights, never the unowned counter-outcome in payout quotes."""
    ids = set()
    for cycle in business["cycles"].values():
        ids.add(cycle.get("token_id"))
    for target in business["targets"].values():
        # Older targets carried only the owning cycle key.
        cycle = business["cycles"].get(target.get("event_id"))
        tid = target.get("token_id", cycle.get("token_id") if cycle else None)
        if cycle and cycle.get("token_id") != tid:
            raise ValueError("目标与持仓引用的合约元数据不一致")
        ids.add(tid)
    for claim in business["claims"].values():
        # Legacy credit summaries can contain only a state and amount.
        if "token_id" in claim or claim.get("state") != "CREDITED":
            ids.add(claim.get("token_id"))
        for field in ("rights", "unburned_rights"):
            rights = claim.get(field, {})
            if not isinstance(rights, dict):
                raise ValueError("结算权利引用无效")
            ids.update(rights)
    if any(not isinstance(tid, str) or not tid for tid in ids):
        raise ValueError("账户缺少有效的合约元数据引用")
    return ids


def check_metadata(store, business, tokens, *, restore=False):
    """Before replay, load remaining closed business rows. During validation,
    check durable rows even when an in-memory token already exists.
    """
    if restore and not store.intent_tokens_match(store.db):
        raise ValueError("订单与索引引用的合约元数据不一致")
    required = store.historical_token_ids()
    required.update(business_token_ids(business))
    if restore:
        # The registry was just decoded from the database. Don't read it twice.
        required.difference_update(tokens)
    for tid, stored in store.tokens_by_id(tuple(required)):
        if restore:
            tokens[tid] = stored
        elif tid not in tokens or _identity(tokens[tid]) != _identity(stored):
            raise ValueError(f"内存与账本合约元数据不一致 ({tid})")
        required.remove(tid)
    if required:
        raise ValueError(f"账本缺少可恢复的合约元数据 ({min(required)})")
    for condition, claim in business["claims"].items():
        if "token_id" not in claim:
            continue
        token = tokens[claim["token_id"]]
        if (
            token.condition_id != condition
            or claim.get("condition_id", condition) != condition
            or claim.get("market_id", token.market_id) != token.market_id
            or claim.get("protocol_version", "v1") != token.protocol_version
        ):
            raise ValueError(f"结算权利与合约元数据不一致 ({token.token_id})")
        # A valid counter-outcome can be present in the same ledger. Merely
        # finding both instruments does not establish ownership of the payout.
        tid = token.token_id
        rights = claim.get("rights")
        payouts = claim.get("payouts")
        pending = claim.get("state") != "CREDITED"
        # Legacy credit summaries can omit either map. A pending claim must
        # still be executable by settlement_fill using the owned token.
        if pending or "rights" in claim:
            if not isinstance(rights, dict) or set(rights) != {tid}:
                raise ValueError(f"结算权利与所持合约不一致 ({tid})")
        if pending or "payouts" in claim:
            if not isinstance(payouts, dict) or tid not in payouts:
                raise ValueError(f"结算权利缺少所持方向的兑付值 ({tid})")
        if "unburned_rights" in claim and claim["unburned_rights"] != rights:
            raise ValueError(f"未销毁的结算权利与所持份额不一致 ({tid})")
