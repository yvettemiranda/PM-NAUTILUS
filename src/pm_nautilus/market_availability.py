"""Public market availability proof, independent of settlement or asset ownership."""

import json

from .rules import valid_asset_id


class MarketUnavailable(ValueError):
    """An expected order deferral for a proven unavailable public market."""


def _array(value):
    result = json.loads(value) if isinstance(value, str) else value
    if not isinstance(result, list):
        raise ValueError("市场身份元数据无效")
    return result


def market_version(raw):
    version = raw.get("version")
    # Legacy CTF snapshots had no version or positionIds. Never infer V2 from
    # the presence of a field, or use a V2 market's clobTokenIds as CTF IDs.
    if version is None and raw.get("positionIds") is None:
        return "v1"
    if version not in ("v1", "v2"):
        raise ValueError("市场协议身份不匹配")
    return version


def market_assets(raw, version, *, legacy_payout=False):
    ids = raw.get("positionIds") if version == "v2" else _array(raw.get("clobTokenIds"))
    if (
        not isinstance(ids, list)
        or len(ids) != 2
        or not all(valid_asset_id(tid) for tid in ids)
        or ids[0] == ids[1]
    ):
        raise ValueError("市场 Token/Outcome 身份不匹配")
    if legacy_payout and version == "v1" and "version" not in raw and "outcomes" not in raw:
        return ids, None
    outcomes = _array(raw.get("outcomes"))
    if (
        len(outcomes) != 2
        or any(not isinstance(outcome, str) or not outcome.strip() for outcome in outcomes)
        or outcomes[0] == outcomes[1]
    ):
        raise ValueError("市场 Token/Outcome 身份不匹配")
    return ids, outcomes


def verify_assets(raw, token, known_tokens=(), *, legacy_payout=False):
    if not isinstance(raw, dict):
        raise ValueError("市场身份元数据无效")
    if str(raw.get("id")) != token.market_id or raw.get("conditionId") != token.condition_id:
        raise ValueError("市场 Market/Condition 身份不匹配")
    version = market_version(raw)
    if token.protocol_version != version:
        raise ValueError("市场协议身份不匹配")
    ids, outcomes = market_assets(raw, version, legacy_payout=legacy_payout)
    for known in (token, *known_tokens):
        if known.market_id == token.market_id and known.condition_id == token.condition_id:
            if (
                known.protocol_version != version
                or known.token_id not in ids
                or (outcomes is not None and outcomes[ids.index(known.token_id)] != known.direction)
            ):
                raise ValueError("市场 Token/Outcome 身份不匹配")
    return ids


def trading_eligible(raw, version):
    return raw.get("tradingEligible", True) is True and (
        version != "v2" or raw.get("resolutionStatus", "active") == "active"
    )


def market_state(raw, token, known_tokens=()):
    """Validate immutable identity before classifying explicit venue flags.

    Absence, malformed fields and an unrelated market are never reopening or
    settlement evidence. A title, slug or outcome price cannot remap ownership.
    """
    verify_assets(raw, token, known_tokens)
    flags = ("active", "closed", "archived", "acceptingOrders", "enableOrderBook")
    if any(type(raw.get(key)) is not bool for key in flags):
        raise ValueError("市场交易状态元数据无效")
    if raw["archived"]:
        if raw["active"] is False and raw["acceptingOrders"] is False:
            return "archived"
        raise ValueError("市场交易状态互相矛盾")
    stopped = sum(
        (not raw["active"], not raw["acceptingOrders"], not raw["enableOrderBook"], raw["closed"])
    )
    if raw["acceptingOrders"] is False and stopped >= 2:
        return "halted"
    if stopped == 0 and trading_eligible(raw, token.protocol_version):
        return "open"
    raise ValueError("市场停止交易证据不足")


def missing_orderbook(response):
    """Only the documented application error is absent-book evidence."""
    if response.status_code != 404:
        return False
    try:
        raw = response.json()
    except (ValueError, TypeError):
        return False
    return (
        isinstance(raw, dict)
        and raw.get("error") == "No orderbook exists for the requested token id"
    )
