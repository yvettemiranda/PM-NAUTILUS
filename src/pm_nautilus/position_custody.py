"""Exact, read-only CTF custody and proof of resolved, worthless external tokens.

Every fact is read at one Polygon block. Public position display quantities and
prices are never evidence of custody or a redemption entitlement.
"""

from collections.abc import Iterable
import re

from web3 import Web3

from .config import SCALE
from .preflight import _read_parallel
from .redemption import CTF, PUSD


USDC_E = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
COLLATERALS = (PUSD, USDC_E)
UINT256_MAX = (1 << 256) - 1
NULL_PARENT = bytes(32)


def token_id(value):
    """Require one canonical decimal uint256 token identity."""
    if (
        type(value) is not str
        or not re.fullmatch(r"(?:0|[1-9][0-9]*)", value)
        or len(value) > 78
        or int(value) > UINT256_MAX
    ):
        raise ValueError("Invalid CTF token identity")
    return value


def _uint(value):
    if type(value) is not int or not 0 <= value <= UINT256_MAX:
        raise ValueError("Invalid CTF integer response")
    return value


class PositionCustody:
    def __init__(self, rpc, funder, *, confirmations=0):
        if not isinstance(funder, str) or not Web3.is_address(funder):
            raise ValueError("Invalid custody wallet")
        self.rpc = rpc
        self.funder = Web3.to_checksum_address(funder)
        self.block = None
        self.confirmations = confirmations

    def _anchor(self):
        if self.block is not None:
            return
        if int(self.rpc.query("eth_chainId", []), 16) != 137:
            raise ValueError("Custody RPC is not Polygon")
        block = self.rpc.query("eth_blockNumber", [])
        if not isinstance(block, str) or not re.fullmatch(r"0x[0-9a-fA-F]+", block):
            raise ValueError("Invalid custody block")
        if self.confirmations:
            height = int(block, 16) - self.confirmations
            if height < 0:
                raise ValueError("Insufficient custody block history")
            block = hex(height)
        self.rpc.block = block
        code = self.rpc.query("eth_getCode", [CTF, block])
        if not isinstance(code, str) or not re.fullmatch(r"0x(?:[0-9a-fA-F]{2})+", code):
            raise ValueError("CTF contract is not deployed")
        self.block = block

    def balances(self, token_ids: Iterable[str]):
        if isinstance(token_ids, (str, bytes)):
            raise ValueError("Invalid custody token collection")
        ids = tuple(dict.fromkeys(token_id(value) for value in token_ids))
        if not ids:
            return {}
        self._anchor()
        amounts = _read_parallel(
            [
                lambda tid=tid: self.rpc.call(
                    CTF,
                    "balanceOf(address,uint256)",
                    (self.funder, int(tid)),
                    ("address", "uint256"),
                )
                for tid in ids
            ]
        )
        return dict(zip(ids, map(_uint, amounts), strict=True))

    def is_resolved_zero(self, row):
        """Ignore only a proven CTF binary loss, without burning or claiming it."""
        if not isinstance(row, dict):
            raise ValueError("Invalid external position metadata")
        if row.get("negative_risk") is not False:
            return False
        tid = token_id(row.get("token_id"))
        opposite = token_id(row.get("opposite_token_id"))
        if tid == opposite:
            raise ValueError("External outcome identities are duplicated")
        condition_raw, index = row.get("condition_id"), row.get("outcome_index")
        if (
            not isinstance(condition_raw, str)
            or not re.fullmatch(r"0x[0-9a-fA-F]{64}", condition_raw)
            or type(index) is not int
            or index not in (0, 1)
        ):
            raise ValueError("Incomplete external binary position metadata")
        condition = bytes.fromhex(condition_raw[2:])
        self._anchor()
        slots = _uint(
            self.rpc.call(CTF, "getOutcomeSlotCount(bytes32)", (condition,), ("bytes32",))
        )
        if slots != 2:
            return False
        collections = _read_parallel(
            [
                lambda outcome=outcome: self.rpc.call(
                    CTF,
                    "getCollectionId(bytes32,bytes32,uint256)",
                    (NULL_PARENT, condition, 1 << outcome),
                    ("bytes32", "bytes32", "uint256"),
                    ("bytes32",),
                )
                for outcome in (0, 1)
            ]
        )
        if any(not isinstance(value, bytes) or len(value) != 32 for value in collections):
            raise ValueError("Invalid CTF collection identity")
        positions = _read_parallel(
            [
                lambda collateral=collateral, collection=collection: self.rpc.call(
                    CTF,
                    "getPositionId(address,bytes32)",
                    (collateral, collection),
                    ("address", "bytes32"),
                )
                for collateral in COLLATERALS
                for collection in collections
            ]
        )
        positions = list(map(_uint, positions))
        matches = sum(
            pair[index] == int(tid) and pair[1 - index] == int(opposite)
            for pair in (positions[:2], positions[2:])
        )
        if matches != 1:
            return False
        payouts = _read_parallel(
            [
                lambda: self.rpc.call(
                    CTF, "payoutDenominator(bytes32)", (condition,), ("bytes32",)
                ),
                *[
                    lambda outcome=outcome: self.rpc.call(
                        CTF,
                        "payoutNumerators(bytes32,uint256)",
                        (condition, outcome),
                        ("bytes32", "uint256"),
                    )
                    for outcome in (0, 1)
                ],
            ]
        )
        denominator, *numerators = map(_uint, payouts)
        if denominator == 0:
            return False
        if sum(numerators) != denominator:
            raise ValueError("Invalid CTF resolution payouts")
        if numerators[index] != 0:
            return False
        # A positive opposite balance remains an obligation to reconcile. Never
        # use an API price or a rounded payout to dismiss that other entitlement.
        return self.balances((opposite,))[opposite] == 0

    def verify_owned_loss(self, claim):
        """Prove this program's full standard-market loss at the anchored block."""
        if claim.get("neg_risk") is not False or claim.get("amount") != 0:
            raise ValueError("Unsupported zero-payout claim")
        tid = token_id(claim["token_id"])
        pair = tuple(claim["payouts"])
        if len(pair) != 2 or tid not in pair or claim["payouts"][tid] != 0:
            raise ValueError("Invalid zero-payout outcomes")
        index = pair.index(tid)
        if claim["payouts"][pair[1 - index]] != SCALE:
            raise ValueError("Invalid opposite outcome payout")
        quantity = _uint(claim["rights"][tid])
        if not quantity or claim["rights"] != {tid: quantity}:
            raise ValueError("Invalid zero-payout rights")
        row = {
            "condition_id": claim["condition_id"],
            "token_id": tid,
            "opposite_token_id": pair[1 - index],
            "outcome_index": index,
            "negative_risk": False,
        }
        if not self.is_resolved_zero(row) or self.balances((tid,))[tid] != quantity:
            raise ValueError("Zero payout or exact owned balance could not be verified")
        return self.block


def unburned_rights(claim, *, credited_only=True):
    """Before local credit the original cycle still owns these same shares."""
    if not claim or ("unburned_rights" not in claim and "zero_payout_block" not in claim):
        return {}
    if credited_only and claim.get("state") != "CREDITED":
        return {}
    tid = token_id(claim["token_id"])
    rights = claim.get("unburned_rights")
    if (
        claim.get("state") not in {"CONFIRMED", "CREDITED"}
        or claim.get("cash_included") is not True
        or claim.get("neg_risk") is not False
        or claim.get("amount") != 0
        or claim["payouts"].get(tid) != 0
        or not isinstance(claim.get("zero_payout_block"), str)
        or not re.fullmatch(r"0x[0-9a-f]+", claim["zero_payout_block"])
        or not isinstance(rights, dict)
        or set(rights) != {tid}
        or not _uint(rights[tid])
        or rights != claim["rights"]
    ):
        raise ValueError("Invalid unburned settlement rights")
    return rights


def ledger_wallet_positions(business):
    """Known wallet custody includes only our active cycles and unburned losses."""
    positions = {}
    for cycle in business["cycles"].values():
        tid, quantity = cycle["token_id"], _uint(cycle["quantity"])
        positions[tid] = positions.get(tid, 0) + quantity
    for claim in business["claims"].values():
        for tid, quantity in unburned_rights(claim).items():
            positions[tid] = positions.get(tid, 0) + quantity
    return positions
