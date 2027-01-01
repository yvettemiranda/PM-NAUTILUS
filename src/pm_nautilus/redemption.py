"""Condition-scoped settlement rights and recoverable Polygon redemption.

The RPC signer is constructed only behind the explicit server LIVE gate. EOA and
single-owner Safe are supported; no account abstraction or manual positions are claimed.
"""

import asyncio
import json
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from threading import Lock
import httpx
from web3 import Web3
from web3.exceptions import ContractLogicError, TransactionNotFound, Web3RPCError

from .config import SCALE
from .market import GAMMA, resolution
from .rules import cost

PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
CTF = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
ADAPTERS = {
    False: "0xAdA100Db00Ca00073811820692005400218FcE1f",
    True: "0xadA2005600Dec949baf300f4C6120000bDB6eAab",
}
EXCHANGES = (
    "0xE111180000d2663C0091e4f400237545B87B996B",
    "0xe2222d279d744050d28e00520010520000310F59",
)
APPROVAL_KEY = "redemption_approval"
ZERO = "0x" + "00" * 20
# Stable workers let Web3's per-thread HTTP sessions reuse their connections.
_RPC_READ_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pm-polygon-read")
# After this many batch-only failures, buy checks use separate reads until restart.
BATCH_READ_FAILURE_LIMIT = 2
_ACCOUNT_LOCKS = {}
_ACCOUNT_LOCKS_GUARD = Lock()
RESOLUTION_CONCURRENCY = 4
AVAILABILITY_EXTRA_MARKETS_PER_RUN = 16
REDEMPTION_CONFIRMATIONS = 32


class RedemptionCheckError(ValueError):
    """A static, application-owned message that is safe to persist for the UI."""

    def __init__(self, message, *, code="APPROVAL_CHECK_FAILED"):
        super().__init__(message)
        self.code = code


_APPROVAL_ERRORS = {
    "INSUFFICIENT_POL": "签名账户 POL 不足以支付链上手续费，请补足签名账户的 POL 后重试。",
    "PREPARATION_FAILED": "授权交易准备未完成，请核对钱包和 RPC 后重试；未广播新交易。",
    "TRANSACTION_REVERTED": "授权交易模拟未通过，请核对钱包和当前链上状态后重试；未广播新交易。",
    "APPROVAL_CHECK_FAILED": "授权交易核对未通过，请先核对钱包、账户 nonce 和原交易状态后重试。",
    "RPC_REJECTED": "RPC 拒绝了本次提交；原交易已保留，请先核对原交易状态后继续。",
    "TX_FEE_REJECTED": "RPC 拒绝了本次交易费用；原交易已保留，不会自动更换费用或创建新交易。",
    "TX_NONCE_REJECTED": "RPC 拒绝了本次交易 nonce；原交易已保留，须先核对原交易和账户 nonce。",
    "RPC_RESULT_UNKNOWN": "交易提交结果尚未确认；原交易已保留，继续时只会核对并重发同一交易。",
    "RPC_RECEIPT_UNAVAILABLE": "暂时无法核对原交易回执；原交易已保留，请稍后继续核对。",
    "TX_RECEIPT_FAILED": "链上回执确认授权未成功；请核对原因后重新确认授权。",
}


def approval_error_public(record):
    """Never expose a provider exception or trust a stored free-form message."""
    code = record.get("errorCode") if isinstance(record, dict) else None
    stage = record.get("stage") if isinstance(record, dict) else None
    if code is None:
        return {"errorCode": None, "errorMessage": None, "stage": None}
    if (
        not isinstance(code, str)
        or code not in _APPROVAL_ERRORS
        or not isinstance(stage, str)
        or stage not in {"prepare", "broadcast", "receipt"}
    ):
        raise RedemptionCheckError("赎回授权故障记录无效，须先核对原交易")
    return {"errorCode": code, "errorMessage": _APPROVAL_ERRORS[code], "stage": stage}


def _rpc_error_text(error):
    # Inspect details only to select a fixed code; never persist or return them.
    response = getattr(error, "rpc_response", None)
    details = response.get("error") if isinstance(response, dict) else None
    message = details.get("message") if isinstance(details, dict) else None
    return (message if isinstance(message, str) else str(error))[:4096].lower()


def _approval_error_code(error, stage):
    if isinstance(error, RedemptionCheckError):
        return error.code if error.code in _APPROVAL_ERRORS else "APPROVAL_CHECK_FAILED"
    if isinstance(error, (Web3RPCError, ValueError, ContractLogicError)):
        text = _rpc_error_text(error)
        if isinstance(error, ContractLogicError) or "execution reverted" in text:
            return "TRANSACTION_REVERTED" if stage == "prepare" else "RPC_REJECTED"
        if any(term in text for term in ("insufficient funds", "insufficient balance for gas")):
            return "INSUFFICIENT_POL"
        if stage == "broadcast":
            if any(
                term in text
                for term in ("underpriced", "fee too low", "gas price below", "base fee")
            ):
                return "TX_FEE_REJECTED"
            if any(
                term in text for term in ("nonce too low", "nonce too high", "nonce has already")
            ):
                return "TX_NONCE_REJECTED"
            if any(
                term in text
                for term in (
                    "intrinsic gas too low",
                    "exceeds block gas limit",
                    "invalid sender",
                    "invalid chain",
                    "unsupported transaction type",
                )
            ):
                return "RPC_REJECTED"
    return "PREPARATION_FAILED" if stage == "prepare" else "RPC_RESULT_UNKNOWN"


def _set_approval_error(record, code, stage):
    record.update(
        errorCode=code,
        stage=stage,
        networkError=code in {"RPC_RESULT_UNKNOWN", "RPC_RECEIPT_UNAVAILABLE"},
    )


def _clear_approval_error(record):
    for key in ("errorCode", "errorMessage", "stage", "networkError"):
        record.pop(key, None)


def _account_lock(path):
    # The process lock excludes another application process. This mutex also
    # covers authorization workers and owner-loop redemption preparations.
    key = str(Path(path).resolve())
    with _ACCOUNT_LOCKS_GUARD:
        return _ACCOUNT_LOCKS.setdefault(key, Lock())


def _nonce_key(wallet):
    address = getattr(getattr(wallet, "signer", None), "address", None)
    return f"polygon_nonce_floor:{address.lower()}" if isinstance(address, str) else None


def _nonce(pending):
    value = pending.get("nonce")
    if type(value) is not int or value < 0:
        raise RedemptionCheckError("链上交易 nonce 记录无效，须先核对原交易")
    return value


def _pending_owners(db):
    """Existing durable raw transactions are the account's nonce ownership."""
    row = db.execute("SELECT value FROM meta WHERE key='business'").fetchone()
    business = json.loads(row[0]) if row else {}
    if business.get("_storage_version") == 2:
        claims = (
            (key, json.loads(payload))
            for key, payload in db.execute(
                "SELECT key,payload FROM business_parts WHERE collection='claims'"
            )
        )
    else:
        claims = business.get("claims", {}).items()
    owners = [(("CLAIM", key), value) for key, value in claims if value.get("state") == "SUBMITTED"]
    row = db.execute("SELECT value FROM meta WHERE key=?", (APPROVAL_KEY,)).fetchone()
    approval = json.loads(row[0]) if row else None
    if approval is not None:
        if not isinstance(approval, dict):
            raise RedemptionCheckError("赎回授权记录无效，不能准备新交易")
        if approval.get("status") == "ACTIVE":
            owners.append((("APPROVAL", None), approval.get("pending")))
    return owners


def _check_account_owner(db, owner, *, preparing=False, pending=None):
    others = [(key, value) for key, value in _pending_owners(db) if key != owner]
    if preparing and others:
        raise RedemptionCheckError("账户已有待确认链上交易，须先继续核对原交易")
    if pending is not None:
        nonce = _nonce(pending)
        if any(value is None or _nonce(value) == nonce for _, value in others):
            raise RedemptionCheckError("账户待确认交易 nonce 冲突，须先核对原交易")


def _check_prepared_nonce(db, wallet, pending):
    nonce = _nonce(pending)
    key = _nonce_key(wallet)
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone() if key else None
    if row is not None:
        floor = json.loads(row[0])
        if type(floor) is not int or floor < 0 or nonce <= floor:
            raise RedemptionCheckError("RPC nonce 未超过本账户已确认交易，请稍后重新核对")


def _consume_nonce(db, wallet, pending):
    key = _nonce_key(wallet)
    nonce = _nonce(pending)
    if key is None:
        return
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    previous = json.loads(row[0]) if row else -1
    if type(previous) is not int:
        raise RedemptionCheckError("本账户已确认 nonce 记录无效")
    db.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(max(previous, nonce))),
    )


async def _finish_rpc(operation, *, cleanup_cancelled_result=None):
    """Join uninterruptible RPC workers before releasing lifecycle ownership."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled() and task.exception() is None and cleanup_cancelled_result:
            cleanup_cancelled_result(task.result())
        raise


def abi(name, args, outputs=(), view=True):
    return {
        "type": "function",
        "name": name,
        "stateMutability": "view" if view else "nonpayable",
        "inputs": [{"name": f"a{i}", "type": t} for i, t in enumerate(args)],
        "outputs": [{"name": f"r{i}", "type": t} for i, t in enumerate(outputs)],
    }


TOKEN_ABI = [
    abi("balanceOf", ["address", "uint256"], ["uint256"]),
    abi("isApprovedForAll", ["address", "address"], ["bool"]),
    abi("setApprovalForAll", ["address", "bool"], view=False),
    abi("payoutDenominator", ["bytes32"], ["uint256"]),
    abi("payoutNumerators", ["bytes32", "uint256"], ["uint256"]),
]
REDEEM_ABI = [abi("redeemPositions", ["address", "bytes32", "bytes32", "uint256[]"], view=False)]
SAFE_ABI = [
    abi("getOwners", [], ["address[]"]),
    abi("getThreshold", [], ["uint256"]),
    abi(
        "execTransaction",
        [
            "address",
            "uint256",
            "bytes",
            "uint8",
            "uint256",
            "uint256",
            "uint256",
            "address",
            "address",
            "bytes",
        ],
        ["bool"],
        False,
    ),
]


class PolygonWallet:
    def __init__(self, settings):
        self.w3 = Web3(Web3.HTTPProvider(settings["rpc_url"], request_kwargs={"timeout": 20}))
        self.signer = self.w3.eth.account.from_key(settings["private_key"])
        self.funder = Web3.to_checksum_address(settings["funder"])
        self.signature_type = settings["signature_type"]
        if type(self.signature_type) is not int or self.signature_type not in (0, 2):
            raise RedemptionCheckError("当前赎回支持 EOA(0) 与单签 Safe(2)，须先核对实际钱包类型")
        if self.signature_type == 0 and self.funder != self.signer.address:
            raise RedemptionCheckError("EOA资金账户必须与签名账户相同")
        self.auto_approve = settings.get("auto_approve_redemption") is True
        self.ctf = self.w3.eth.contract(address=CTF, abi=TOKEN_ABI)

    @staticmethod
    def _parallel_reads(calls):
        """Read independent RPC facts concurrently, with no cache or write calls."""
        if not calls:
            return []
        # Web3's HTTPProvider keeps a separate requests session per worker thread.
        # Bound concurrency avoids a large burst against a rate-limited Polygon RPC.
        futures = [_RPC_READ_POOL.submit(call) for call in calls]
        wait(futures)
        return [future.result() for future in futures]

    def _code_addresses(self):
        contracts = [
            Web3.to_checksum_address(address) for address in (CTF, PUSD, *ADAPTERS.values())
        ]
        # EOA signer and funder are the same address; one fresh read covers both.
        return contracts, list(dict.fromkeys([*contracts, self.signer.address, self.funder]))

    @staticmethod
    def _check_chain(chain_id):
        if chain_id != 137:
            raise RedemptionCheckError("RPC不是Polygon主网")

    def _check_codes(self, contracts, codes):
        if any(not codes[address] for address in contracts):
            raise RedemptionCheckError("官方合约地址没有部署代码")
        if codes[self.signer.address]:
            raise RedemptionCheckError("签名账户含有合约或委托代码，需先单独核对")
        if self.signature_type == 2:
            if not codes[self.funder]:
                raise RedemptionCheckError("资金地址不是已部署的Safe")
        elif codes[self.funder]:
            raise RedemptionCheckError("EOA资金地址含有合约代码")

    def _check_safe(self, owners, threshold):
        if threshold != 1 or len(owners) != 1 or owners[0].lower() != self.signer.address.lower():
            raise RedemptionCheckError("Safe须为本签名账户可执行的单签钱包")

    def _safe(self):
        return self.w3.eth.contract(address=self.funder, abi=SAFE_ABI)

    def preflight(self):
        self._check_chain(self.w3.eth.chain_id)
        contracts, addresses = self._code_addresses()
        codes = dict(
            zip(
                addresses,
                self._parallel_reads(
                    [partial(self.w3.eth.get_code, address) for address in addresses]
                ),
                strict=True,
            )
        )
        self._check_codes(contracts, codes)
        if self.signature_type == 2:
            safe = self._safe()
            owners, threshold = self._parallel_reads(
                [safe.functions.getOwners().call, safe.functions.getThreshold().call]
            )
            self._check_safe(owners, threshold)

    def _approval_call(self, operator):
        return self.ctf.functions.isApprovedForAll(self.funder, Web3.to_checksum_address(operator))

    @staticmethod
    def _check_approvals(operators, values):
        approvals = {key: value for (key, _), value in zip(operators, values, strict=True)}
        if any(type(value) is not bool for value in approvals.values()):
            raise RedemptionCheckError("份额授权查询结果无效")
        return approvals

    def _operator_approvals(self, operators):
        operators = tuple(operators.items())
        values = self._parallel_reads(
            [self._approval_call(operator).call for _, operator in operators]
        )
        return self._check_approvals(operators, values)

    def adapter_approvals(self):
        return self._operator_approvals(ADAPTERS)

    @staticmethod
    def _buy_operators():
        return ADAPTERS | {exchange: exchange for exchange in EXCHANGES}

    @staticmethod
    def _require_buy_approvals(approvals):
        if not all(approvals[exchange] is True for exchange in EXCHANGES):
            raise RedemptionCheckError("交易所卖出份额授权尚未确认，不能新买入")
        if not all(approvals[neg_risk] is True for neg_risk in ADAPTERS):
            raise RedemptionCheckError("赎回适配器授权尚未确认，不能新买入")

    def _batch_reads(self, add_requests):
        """Send fresh read requests in one JSON-RPC batch round trip.

        ``add_requests`` adds every read and returns how many it added. Any
        transport, RPC, decoding or count failure raises; nothing is cached.
        """
        with self.w3.batch_requests() as batch:
            expected = add_requests(batch)
            results = list(batch.execute())
        if len(results) != expected:
            raise ValueError("batched RPC returned an unexpected number of results")
        return results

    def _batched_or_separate(self, add_requests, separate):
        """Return ``(True, batch results)`` or ``(False, separate())``.

        The batch carries exactly the reads the separate path makes. If the RPC
        cannot answer it, ``separate()`` repeats every read and alone decides.
        A batch failure followed by a separate success counts toward using
        separate reads only, for RPCs that do not support batches.
        """
        attempted = getattr(self, "_batch_failures", 0) < BATCH_READ_FAILURE_LIMIT
        if attempted:
            try:
                # Persistent pool workers keep warm per-thread RPC sessions.
                results = _RPC_READ_POOL.submit(self._batch_reads, add_requests).result()
            except Exception:
                pass
            else:
                self._batch_failures = 0
                return True, results
        value = separate()
        if attempted:
            self._batch_failures = getattr(self, "_batch_failures", 0) + 1
        return False, value

    def _separate_buy_preflight(self):
        self.preflight()
        self._require_buy_approvals(self._operator_approvals(self._buy_operators()))

    def buy_preflight(self):
        """Fresh wallet, Safe and approval checks before every new buy.

        Fast path: chain, code, Safe owner/threshold and every approval in one
        batched round trip, checked by the same validators as the separate
        path, so its findings are final. Nothing is ever reused between buys.
        """
        operators = tuple(self._buy_operators().items())
        plan = {}

        def add(batch):
            contracts, addresses = self._code_addresses()
            safe = self._safe() if self.signature_type == 2 else None
            plan.update(contracts=contracts, addresses=addresses, safe=safe)
            batch.add(self.w3.eth.chain_id)
            for address in addresses:
                batch.add(self.w3.eth.get_code(address))
            if safe is not None:
                batch.add(safe.functions.getOwners())
                batch.add(safe.functions.getThreshold())
            for _, operator in operators:
                batch.add(self._approval_call(operator))
            return 1 + len(addresses) + (2 if safe is not None else 0) + len(operators)

        batched, results = self._batched_or_separate(add, self._separate_buy_preflight)
        if not batched:
            return
        contracts, addresses, safe = plan["contracts"], plan["addresses"], plan["safe"]
        self._check_chain(results[0])
        codes = results[1 : 1 + len(addresses)]
        self._check_codes(contracts, dict(zip(addresses, codes, strict=True)))
        approvals = results[1 + len(addresses) :]
        if safe is not None:
            owners, threshold, *approvals = approvals
            self._check_safe(owners, threshold)
        self._require_buy_approvals(self._check_approvals(operators, approvals))

    def owned_balances(self, claim):
        return self.token_balances(claim["payouts"])

    def verify_zero_payout(self, claim):
        from .position_custody import PositionCustody
        from .preflight import PublicRPC

        self.preflight()
        with httpx.Client(timeout=20, follow_redirects=False) as client:
            rpc = PublicRPC(client, self.w3.provider.endpoint_uri)
            proof = PositionCustody(rpc, self.funder, confirmations=REDEMPTION_CONFIRMATIONS)
            try:
                block = proof.verify_owned_loss(claim)
            except ValueError as exc:
                raise RedemptionCheckError(
                    "尚未证明两个结果代币、链上零赔付与自有份额完全一致"
                ) from exc
        # A transfer since the confirmed proof must also block local credit.
        latest = self.owned_balances(claim)
        if latest != {tid: claim["rights"].get(tid, 0) for tid in claim["payouts"]}:
            raise RedemptionCheckError("当前链上份额与已确认零回款权利不一致")
        return block

    def token_balances(self, token_ids):
        """Read exact raw CTF balances freshly at one fixed Polygon block."""
        if isinstance(token_ids, (str, bytes)):
            raise RedemptionCheckError("份额余额查询对象无效")
        try:
            ids = tuple(token_ids)
        except TypeError:
            raise RedemptionCheckError("份额余额查询对象无效") from None
        if any(
            not isinstance(tid, str)
            or len(tid) > 78
            or re.fullmatch(r"0|[1-9][0-9]*", tid) is None
            or int(tid) >= 2**256
            for tid in ids
        ) or len(set(ids)) != len(ids):
            raise RedemptionCheckError("份额余额查询对象无效")
        if not ids:
            return {}
        block = self.w3.eth.block_number
        if type(block) is not int or not 0 <= block < 2**256:
            raise RedemptionCheckError("份额余额查询区块无效")
        calls = [self.ctf.functions.balanceOf(self.funder, int(tid)) for tid in ids]

        def add(batch):
            for call in calls:
                batch.add(call.call(block_identifier=block))
            return len(calls)

        _, balances = self._batched_or_separate(
            add,
            lambda: self._parallel_reads(
                [partial(call.call, block_identifier=block) for call in calls]
            ),
        )
        if any(type(value) is not int or not 0 <= value < 2**256 for value in balances):
            raise RedemptionCheckError("份额余额查询结果无效")
        return dict(zip(ids, balances, strict=True))

    def prepare(self, claim):
        self.preflight()
        balances = self.owned_balances(claim)
        if any(balances[tid] != claim["rights"].get(tid, 0) for tid in balances):
            raise RedemptionCheckError("同Condition余额与本程序权利不一致，拒绝覆盖手动资产")
        condition = bytes.fromhex(claim["condition_id"][2:])
        den = self.ctf.functions.payoutDenominator(condition).call()
        if den == 0:
            raise RedemptionCheckError("链上尚未正式结算")
        nums = [self.ctf.functions.payoutNumerators(condition, i).call() for i in (0, 1)]
        if [n * SCALE // den for n in nums] != list(claim["payouts"].values()):
            raise RedemptionCheckError("链上结算比例与官方市场结果不一致")
        target = Web3.to_checksum_address(ADAPTERS[claim["neg_risk"]])
        approved = self.ctf.functions.isApprovedForAll(self.funder, target).call()
        operation = "REDEEM"
        if not approved:
            if not self.auto_approve:
                raise RedemptionCheckError("缺少赎回适配器授权；账户配置后方可开启自动授权")
            call = self.ctf.functions.setApprovalForAll(target, True)
            target = CTF
            operation = "APPROVE"
        else:
            contract = self.w3.eth.contract(address=target, abi=REDEEM_ABI)
            call = contract.functions.redeemPositions(PUSD, bytes(32), condition, [1, 2])
        return self._sign_contract_call(target, call._encode_transaction_data(), operation)

    def prepare_approval(self, neg_risk):
        if type(neg_risk) is not bool:
            raise RedemptionCheckError("赎回授权对象无效")
        self.preflight()
        target = Web3.to_checksum_address(ADAPTERS[neg_risk])
        approved = self.ctf.functions.isApprovedForAll(self.funder, target).call()
        if type(approved) is not bool:
            raise RedemptionCheckError("赎回授权查询结果无效")
        if approved:
            return None
        call = self.ctf.functions.setApprovalForAll(target, True)
        return {
            **self._sign_contract_call(CTF, call._encode_transaction_data(), "APPROVE"),
            "neg_risk": neg_risk,
            "operator": target,
        }

    def _sign_contract_call(self, target, data, operation):
        target = Web3.to_checksum_address(target)
        if self.signature_type == 2:
            safe = self.w3.eth.contract(address=self.funder, abi=SAFE_ABI)
            # Safe's prevalidated signature is valid only when msg.sender is this
            # owner. The outer Polygon transaction is signed by that owner.
            signature = bytes.fromhex(self.signer.address[2:]).rjust(32, b"\0") + bytes(32) + b"\1"
            data = safe.functions.execTransaction(
                target, 0, bytes.fromhex(data[2:]), 0, 0, 0, 0, ZERO, ZERO, signature
            )._encode_transaction_data()
            target = self.funder
        tx = {
            "from": self.signer.address,
            "to": target,
            "data": data,
            "value": 0,
            "chainId": 137,
            "nonce": self.w3.eth.get_transaction_count(self.signer.address, "pending"),
            "gasPrice": self.w3.eth.gas_price,
        }
        balance = self.w3.eth.get_balance(self.signer.address)
        if balance == 0:
            raise RedemptionCheckError(
                _APPROVAL_ERRORS["INSUFFICIENT_POL"], code="INSUFFICIENT_POL"
            )
        try:
            tx["gas"] = self.w3.eth.estimate_gas(tx) * 12 // 10
        except (Web3RPCError, ValueError, ContractLogicError) as exc:
            code = _approval_error_code(exc, "prepare")
            if code in {"INSUFFICIENT_POL", "TRANSACTION_REVERTED"}:
                raise RedemptionCheckError(_APPROVAL_ERRORS[code], code=code) from None
            raise
        if balance < tx["gas"] * tx["gasPrice"]:
            raise RedemptionCheckError(
                _APPROVAL_ERRORS["INSUFFICIENT_POL"], code="INSUFFICIENT_POL"
            )
        signed = self.signer.sign_transaction(tx)
        return {
            "raw_tx": Web3.to_hex(signed.raw_transaction),
            "tx_hash": Web3.to_hex(signed.hash),
            "nonce": tx["nonce"],
            "operation": operation,
        }

    def broadcast(self, claim):
        try:
            result = Web3.to_hex(self.w3.eth.send_raw_transaction(claim["raw_tx"]))
            if result.lower() != claim["tx_hash"].lower():
                raise RedemptionCheckError("RPC返回的交易哈希不一致", code="RPC_RESULT_UNKNOWN")
        except (ValueError, Web3RPCError) as exc:
            if not re.search(r"\b(?:already known|known transaction)\b", _rpc_error_text(exc)):
                raise

    def receipt(self, claim):
        try:
            receipt = self.w3.eth.get_transaction_receipt(claim["tx_hash"])
        except TransactionNotFound:
            return None
        if self.w3.eth.block_number - receipt["blockNumber"] < REDEMPTION_CONFIRMATIONS:
            return None
        if receipt["status"] != 1:
            return {"status": "FAILED", "amount": 0}
        if claim["operation"] == "APPROVE":
            adapter = Web3.to_checksum_address(ADAPTERS[claim["neg_risk"]])
            ok = self.ctf.functions.isApprovedForAll(self.funder, adapter).call()
            return {"status": "APPROVED" if ok else "FAILED", "amount": 0}
        transfer = Web3.keccak(text="Transfer(address,address,uint256)")
        amount = 0
        for log in receipt["logs"]:
            if (
                log["address"].lower() == PUSD.lower()
                and len(log["topics"]) == 3
                and log["topics"][0] == transfer
            ):
                to = "0x" + bytes(log["topics"][2])[-20:].hex()
                if to.lower() == self.funder.lower():
                    amount += int.from_bytes(log["data"], "big")
        if any(self.owned_balances(claim).values()):
            return {"status": "FAILED", "amount": amount}
        return {"status": "CONFIRMED", "amount": amount}


class RedemptionApprovalService:
    """Explicit, durable authorization of both CTF redemption operators."""

    def __init__(self, wallet, ledger_path):
        self.wallet = wallet
        self.ledger_path = Path(ledger_path)

    def _identity(self):
        return {
            "signer": self.wallet.signer.address,
            "funder": self.wallet.funder,
            "signatureType": self.wallet.signature_type,
        }

    def _read(self):
        try:
            with closing(
                sqlite3.connect(self.ledger_path.resolve().as_uri() + "?mode=rw", uri=True)
            ) as db:
                row = db.execute("SELECT value FROM meta WHERE key=?", (APPROVAL_KEY,)).fetchone()
            record = json.loads(row[0]) if row else None
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise RedemptionCheckError("赎回授权记录无法读取") from exc
        if record is not None:
            if (
                not isinstance(record, dict)
                or record.get("version") != 1
                or record.get("status") not in {"ACTIVE", "COMPLETE", "FAILED"}
                or record.get("identity") != self._identity()
                or not isinstance(record.get("remaining"), list)
                or any(type(value) is not bool for value in record["remaining"])
            ):
                raise RedemptionCheckError("赎回授权记录与当前钱包不一致")
            pending = record.get("pending")
            if pending is not None:
                if (
                    not isinstance(pending, dict)
                    or pending.get("operation") != "APPROVE"
                    or type(pending.get("neg_risk")) is not bool
                    or not record["remaining"]
                    or pending["neg_risk"] != record["remaining"][0]
                    or pending.get("operator", "").lower() != ADAPTERS[pending["neg_risk"]].lower()
                    or not isinstance(pending.get("raw_tx"), str)
                    or not isinstance(pending.get("tx_hash"), str)
                ):
                    raise RedemptionCheckError("待确认赎回授权记录无效")
                try:
                    if (
                        Web3.to_hex(Web3.keccak(hexstr=pending["raw_tx"])).lower()
                        != pending["tx_hash"].lower()
                    ):
                        raise ValueError("Transaction hash mismatch")
                except (ValueError, TypeError):
                    raise RedemptionCheckError("待确认赎回授权交易无效") from None
            approval_error_public(record)
            if "networkError" in record and type(record["networkError"]) is not bool:
                raise RedemptionCheckError("赎回授权故障记录无效，须先核对原交易")
        return record

    def _write(self, record, *, consumed=None):
        payload = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        try:
            with closing(
                sqlite3.connect(self.ledger_path.resolve().as_uri() + "?mode=rw", uri=True)
            ) as db:
                db.execute("PRAGMA synchronous=FULL")
                with db:
                    if consumed is not None:
                        _consume_nonce(db, self.wallet, consumed)
                    db.execute(
                        "INSERT INTO meta(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (APPROVAL_KEY, payload),
                    )
        except (OSError, sqlite3.Error) as exc:
            raise RedemptionCheckError("赎回授权记录无法保存，未广播新交易") from exc

    def _public(self, record, approvals, *, network_error=False):
        pending = record.get("pending") if record else None
        if record and record["status"] == "FAILED":
            status = "FAILED"
        elif pending:
            status = "PENDING"
        elif all(approvals.values()) and (record is None or record["status"] == "COMPLETE"):
            status = "APPROVED"
        else:
            status = "MISSING"
        return {
            "status": status,
            "standardApproved": approvals[False],
            "negRiskApproved": approvals[True],
            "pendingTxHash": pending["tx_hash"] if pending else None,
            "networkError": network_error or bool(record and record.get("networkError")),
            **approval_error_public(record),
        }

    def status(self):
        self.wallet.preflight()
        record = self._read()
        approvals = self.wallet.adapter_approvals()
        return self._public(record, approvals)

    def start(self):
        """Only call after a separate explicit approval action for both operators."""
        with _account_lock(self.ledger_path):
            return self._start()

    def _check_owner(self, *, preparing=False, pending=None):
        with closing(
            sqlite3.connect(self.ledger_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            db.execute("BEGIN")
            _check_account_owner(db, ("APPROVAL", None), preparing=preparing, pending=pending)
            if preparing and pending is not None:
                _check_prepared_nonce(db, self.wallet, pending)

    def _start(self):
        self.wallet.preflight()
        record = self._read()
        if record is not None and record["status"] == "ACTIVE":
            return self._advance()
        self._check_owner(preparing=True)
        approvals = self.wallet.adapter_approvals()
        if all(approvals.values()) and (record is None or record["status"] != "ACTIVE"):
            record = {
                "version": 1,
                "status": "COMPLETE",
                "identity": self._identity(),
                "remaining": [],
                "pending": None,
            }
            self._write(record)
            return self._public(record, approvals)
        record = {
            "version": 1,
            "status": "ACTIVE",
            "identity": self._identity(),
            "remaining": [neg_risk for neg_risk in (False, True) if not approvals[neg_risk]],
            "pending": None,
        }
        self._write(record)
        return self._advance()

    def advance(self):
        """Resume a previously authorized transaction without replacing its nonce."""
        with _account_lock(self.ledger_path):
            return self._advance()

    def _advance(self):
        self.wallet.preflight()
        record = self._read()
        approvals = self.wallet.adapter_approvals()
        if record is None or record["status"] != "ACTIVE":
            return self._public(record, approvals)
        pending = record["pending"]
        if pending:
            try:
                result = self.wallet.receipt(pending)
            except Exception:
                _set_approval_error(record, "RPC_RECEIPT_UNAVAILABLE", "receipt")
                self._write(record)
                return self._public(record, approvals)
            if result is None:
                self._check_owner(pending=pending)
                try:
                    self.wallet.broadcast(pending)
                except Exception as exc:
                    _set_approval_error(record, _approval_error_code(exc, "broadcast"), "broadcast")
                    self._write(record)
                    return self._public(record, approvals)
                _clear_approval_error(record)
                self._write(record)
                return self._public(record, approvals)
            if result.get("status") == "FAILED":
                record["status"] = "FAILED"
                _set_approval_error(record, "TX_RECEIPT_FAILED", "receipt")
                self._write(record, consumed=pending)
                return self._public(record, approvals)
            if result.get("status") != "APPROVED":
                raise RedemptionCheckError("赎回授权回执无效")
            record["pending"] = None
            record["remaining"].pop(0)
            _clear_approval_error(record)
            self._write(record, consumed=pending)
            approvals = self.wallet.adapter_approvals()
        while record["remaining"]:
            neg_risk = record["remaining"][0]
            if approvals[neg_risk]:
                record["remaining"].pop(0)
                self._write(record)
                continue
            self._check_owner(preparing=True)
            try:
                prepared = self.wallet.prepare_approval(neg_risk)
            except Exception as exc:
                record["status"] = "FAILED"
                _set_approval_error(record, _approval_error_code(exc, "prepare"), "prepare")
                self._write(record)
                return self._public(record, approvals)
            if prepared is None:
                approvals = self.wallet.adapter_approvals()
                if not approvals[neg_risk]:
                    raise RedemptionCheckError("赎回授权查询结果不一致")
                continue
            record["pending"] = prepared
            self._check_owner(preparing=True, pending=prepared)
            _clear_approval_error(record)
            self._write(record)
            try:
                self.wallet.broadcast(prepared)
            except Exception as exc:
                _set_approval_error(record, _approval_error_code(exc, "broadcast"), "broadcast")
                self._write(record)
                return self._public(record, approvals)
            return self._public(record, approvals)
        approvals = self.wallet.adapter_approvals()
        if not all(approvals.values()):
            raise RedemptionCheckError("赎回授权链上结果不完整")
        record["status"] = "COMPLETE"
        _clear_approval_error(record)
        self._write(record)
        return self._public(record, approvals)


class RedemptionService:
    def __init__(self, runtime, market, wallet=None):
        self.r = runtime
        self.market = market
        self.wallet = wallet
        self.minimum_redeem = 0
        if wallet is not None:
            threshold = os.environ.get("PM_MIN_LIVE_REDEEM_MICROS", "50000")
            if not re.fullmatch(r"[0-9]{1,18}", threshold):
                raise ValueError("PM_MIN_LIVE_REDEEM_MICROS 必须为非负整数微单位")
            self.minimum_redeem = int(threshold)
        self.busy = False
        self._query_generation = None
        self._query_health = {}
        self._limited_round = False

    def _publish_query_health(self):
        """Public aggregate observations never contain ownership or RPC details."""
        if self.market is None:
            return
        rows = list(self._query_health.values())
        failed = [row for row in rows if row["error"] is not None]
        successes = [row["lastSuccessAt"] for row in rows if row["lastSuccessAt"]]
        attempts = [row["lastAttemptAt"] for row in rows if row["lastAttemptAt"]]
        self.market.resolution_status = {
            "enabled": bool(rows),
            "monitoringSince": min((row["monitoringSince"] for row in rows), default=None),
            "freshnessSince": min(
                (row["lastSuccessAt"] or row["monitoringSince"] for row in rows), default=None
            ),
            "lastAttemptAt": max(attempts, default=None),
            # The oldest success is the coverage watermark. A healthy market
            # must never conceal another owned market that has stopped updating.
            "lastSuccessAt": min(successes) if len(successes) == len(rows) and rows else None,
            "failureSince": min((row["failureSince"] for row in failed), default=None),
            "error": failed[0]["error"] if failed else None,
            "consecutiveFailures": max((row["failures"] for row in failed), default=0),
            "affectedMarketCount": len(failed),
            "checkedMarketCount": len(rows),
            "pendingQueryCount": sum(row["pending"] for row in rows),
        }

    def _watch_queries(self, owned, generation):
        if self._query_generation != generation:
            self._query_generation = generation
            self._query_health.clear()
            self._limited_round = False
        keys = {(token.market_id, token.condition_id) for token in owned}
        self._query_health = {key: row for key, row in self._query_health.items() if key in keys}
        now = datetime.now(timezone.utc).isoformat()
        for key in keys:
            self._query_health.setdefault(
                key,
                {
                    "monitoringSince": now,
                    "lastAttemptAt": None,
                    "lastSuccessAt": None,
                    "failureSince": None,
                    "error": None,
                    "failures": 0,
                    "pending": False,
                },
            )
        self._publish_query_health()

    def identify(self, token, payouts):
        r = self.r
        version = getattr(token, "protocol_version", "v1")
        if version != "v1" and (version != "v2" or r.mode != "TEST" or r.store.mode != "TEST"):
            raise ValueError("Protocol V2 仅支持 TEST")
        cycle_key = r.cycle_id(token)
        cycle = r.business["cycles"].get(cycle_key)
        if (
            not cycle
            or cycle["token_id"] != token.token_id
            or token.condition_id in r.business["claims"]
        ):
            return
        if r.active_intents(cycle_key):
            r.cancel_buys(cycle_key)
            return  # No redemption can race outstanding venue inventory changes.
        claim = {
            "condition_id": token.condition_id,
            "market_id": token.market_id,
            "token_id": token.token_id,
            "event_id": cycle_key,
            "neg_risk": token.neg_risk,
            "rights": {token.token_id: cycle["quantity"]},
            "payouts": payouts,
            "amount": cost(payouts[token.token_id], cycle["quantity"]),
            "cost": cycle["cost"],
            "state": "IDENTIFIED",
            "generation": r.store.generation,
            "error": None,
        }
        if r.mode == "TEST":
            # Backup provenance only. Never manufacture dates for legacy claims.
            claim["identified_at_ns"] = r.now
        if version != "v1":
            claim["protocol_version"] = version
        targets = r.business["targets"]
        settled_length = len(r.business["settled"])
        try:
            with r.store.transaction():
                r.business["claims"][token.condition_id] = claim
                r.business["settled"].append(token.condition_id)
                r.business["targets"] = {
                    k: v for k, v in targets.items() if v["event_id"] != cycle_key
                }
                r.store.put("business", r.business)
        except BaseException:
            r.business["claims"].pop(token.condition_id, None)
            del r.business["settled"][settled_length:]
            r.business["targets"] = targets
            raise
        r.refresh_eligibility()

    async def advance(self, claim):
        r = self.r
        if claim["generation"] != r.store.generation or claim["state"] == "CREDITED":
            return
        version = claim.get("protocol_version", "v1")
        # Pre-migration CTF claims may predate retained token metadata.
        token = getattr(r, "tokens", {}).get(claim["token_id"])
        if getattr(token, "protocol_version", "v1") != version or (
            version != "v1" and (version != "v2" or r.mode != "TEST" or r.store.mode != "TEST")
        ):
            raise ValueError("结算权利协议不匹配")
        if r.mode == "TEST":
            if claim["state"] == "IDENTIFIED":
                # Separate observable step; no cash yet. Failed persistence
                # must leave both projections in the original state.
                self._save_claim(claim, dict(claim, state="CONFIRMED", confirmed_at_ns=r.now))
                return
            r.settlement_fill(claim)
            return
        lock = _account_lock(r.store.path)
        await _finish_rpc(
            asyncio.to_thread(lock.acquire), cleanup_cancelled_result=lambda _: lock.release()
        )
        try:
            await self._advance_live(claim)
        finally:
            lock.release()

    def _save_claim(self, claim, change, *, consumed=None):
        before = dict(claim)
        try:
            with self.r.store.transaction():
                claim.clear()
                claim.update(change)
                if consumed is not None:
                    _consume_nonce(self.r.store.db, self.wallet, consumed)
                self.r.store.put("business", self.r.business)
        except BaseException:
            claim.clear()
            claim.update(before)
            raise

    def _small_receivable(self, claim):
        amount = claim["amount"]
        return 0 < amount < self.minimum_redeem or (
            amount == 0 and claim["payouts"][claim["token_id"]] > 0
        )

    async def _confirm_local_loss(self, claim):
        from .position_custody import unburned_rights

        r = self.r
        block = await _finish_rpc(asyncio.to_thread(self.wallet.verify_zero_payout, dict(claim)))
        cycle = r.business["cycles"].get(claim["event_id"])
        tid = claim["token_id"]
        if (
            claim["generation"] != r.store.generation
            or cycle is None
            or cycle["token_id"] != tid
            or {tid: cycle["quantity"]} != claim["rights"]
            or r.active_intents(claim["event_id"])
        ):
            raise RedemptionCheckError("零回款核对期间账本权利发生变化")
        confirmed = dict(
            claim,
            state="CONFIRMED",
            cash_included=True,
            zero_payout_block=block,
            unburned_rights=dict(claim["rights"]),
            error=None,
        )
        unburned_rights(confirmed, credited_only=False)
        self._save_claim(claim, confirmed)

    async def _advance_live(self, claim):
        r = self.r
        if claim["generation"] != r.store.generation or claim["state"] in {"CREDITED", "FAILED"}:
            return
        owner = ("CLAIM", claim["condition_id"])
        if claim["state"] in {"IDENTIFIED", "RETRY", "DEFERRED_SMALL"}:
            if self._small_receivable(claim):
                if claim["state"] != "DEFERRED_SMALL":
                    self._save_claim(claim, dict(claim, state="DEFERRED_SMALL", error=None))
                return
            if claim["amount"] == 0 and claim["neg_risk"] is False:
                token = r.tokens[claim["token_id"]]
                if token.neg_risk is not False or token.condition_id != claim["condition_id"]:
                    raise RedemptionCheckError("零回款凭证与市场身份不一致")
                if not token.augmented_neg_risk:
                    await self._confirm_local_loss(claim)
                    r.settlement_fill(claim)
                    return
            if any(key != owner for key, _ in _pending_owners(r.store.db)):
                return

            def adopt(prepared):
                _check_prepared_nonce(r.store.db, self.wallet, prepared)
                self._save_claim(claim, dict(claim, **prepared, state="SUBMITTED", error=None))

            prepared = await _finish_rpc(
                asyncio.to_thread(self.wallet.prepare, dict(claim)), cleanup_cancelled_result=adopt
            )
            # Adoption runs on the owner loop, including cancellation after the
            # worker signs. A failed save cannot be followed by a broadcast.
            adopt(prepared)
        if claim["state"] == "SUBMITTED":
            result = await _finish_rpc(asyncio.to_thread(self.wallet.receipt, dict(claim)))
            if result is None:
                _check_account_owner(r.store.db, owner, pending=claim)
                await _finish_rpc(asyncio.to_thread(self.wallet.broadcast, dict(claim)))
                return  # Same raw bytes only, even after a timeout/restart.
            updated = dict(claim)
            if result["status"] == "APPROVED":
                updated["approval_hash"] = updated.pop("tx_hash")
                updated.pop("raw_tx", None)
                updated["state"] = "IDENTIFIED"
            elif result["status"] == "FAILED":
                updated["state"] = "FAILED"
                updated["error"] = "链上执行失败或权利未全部赎回；需要核对"
            elif result["status"] != "CONFIRMED":
                raise RedemptionCheckError("赎回交易回执无效")
            elif result["amount"] != claim["amount"]:
                updated["state"] = "FAILED"
                updated["error"] = "实际回款与自有应收不一致"
            else:
                updated["state"] = "CONFIRMED"
            # The receipt confirms consumption of the account nonce even when
            # asset or amount checks correctly prevent ledger credit.
            self._save_claim(claim, updated, consumed=dict(claim))
        if claim["state"] == "CONFIRMED":
            if "unburned_rights" in claim or "zero_payout_block" in claim:
                from .position_custody import unburned_rights

                unburned_rights(claim, credited_only=False)
                r.settlement_fill(claim)
                return
            # Refresh the actual venue cash balance first. The settlement native
            # event closes own inventory; it never invents spendable LIVE cash.
            await r.client._update_account_state()
            if not claim.get("cash_included"):
                return
            claim["error"] = None
            r.store.put("business", r.business)
            r.settlement_fill(claim)

    async def run_once(self):
        if self.busy:
            return
        self.busy = True
        try:
            r = self.r
            generation = r.store.generation
            owned = [
                r.tokens[cycle["token_id"]]
                for cycle in list(r.business["cycles"].values())
                if r.tokens[cycle["token_id"]].condition_id not in r.business["claims"]
            ]
            self._watch_queries(owned, generation)
            claims = asyncio.PriorityQueue()
            queued = set()

            def enqueue_claims():
                if r.store.generation != generation:
                    return
                for key, claim in list(r.business["claims"].items()):
                    if claim["state"] == "DEFERRED_SMALL" and self._small_receivable(claim):
                        continue
                    if key not in queued and claim["state"] not in {"CREDITED", "FAILED"}:
                        queued.add(key)
                        # Finish existing transfers and normal receivables ahead
                        # of a backlog of zero-payout proofs. Keep FIFO within
                        # each class, including newly resolved markets this round.
                        priority = 0
                        if r.mode == "LIVE" and claim["state"] not in {"SUBMITTED", "CONFIRMED"}:
                            priority = 2 if claim.get("amount") == 0 else 1
                        claims.put_nowait((priority, len(queued), claim))

            async def advance_claims():
                while True:
                    _, _, claim = await claims.get()
                    if claim is None:
                        return
                    if r.store.generation != generation:
                        continue
                    try:
                        await self.advance(claim)
                    except Exception as exc:
                        if r.store.generation != generation:
                            continue
                        claim["error"] = (
                            str(exc)
                            if isinstance(exc, RedemptionCheckError)
                            else type(exc).__name__
                        )
                        r.store.put("business", r.business)

            # Claims already identified must progress while unrelated public
            # market requests are waiting. One consumer preserves account nonce
            # serialization and advances each claim at most once per round.
            enqueue_claims()
            if self._limited_round:
                # Resume with the least recently attempted markets. Repeated
                # throttling must not leave the tail of a large ledger unseen.
                owned.sort(
                    key=lambda t: self._query_health[t.market_id, t.condition_id]["lastAttemptAt"]
                    or ""
                )
                self._limited_round = False
            work = [(token, True) for token in owned]
            covered = {(token.market_id, token.condition_id) for token in owned}
            # A cycle may be sold or settled while its public market remains
            # quarantined. Keep bounded observation alive so fresh reopening
            # proof can restore future eligibility without a process restart.
            extra_count = 0
            due = getattr(self.market, "availability_refresh_due", None)
            for tid in tuple(getattr(r, "market_availability", {})):
                token = r.tokens.get(tid)
                if token is None:
                    # Identity already released by the existing retention policy;
                    # discard only its transient observation, never financial rows.
                    r.market_availability.pop(tid, None)
                    getattr(r, "market_recovering", set()).discard(tid)
                    continue
                if (token.market_id, token.condition_id) in covered:
                    continue
                if due is None or not due(token):
                    continue
                covered.add((token.market_id, token.condition_id))
                work.append((token, False))
                extra_count += 1
                if extra_count >= AVAILABILITY_EXTRA_MARKETS_PER_RUN:
                    break
            tokens = iter(work)

            async def query_resolutions():
                for token, check_resolution in tokens:
                    if self._limited_round or r.store.generation != generation:
                        return
                    # Existing owned-position checks also observe public market
                    # availability. Proven unavailable books use a bounded poll;
                    # normal settlement proof and claim progression stay intact.
                    due = getattr(self.market, "availability_refresh_due", None)
                    unavailable = getattr(r, "market_availability", {})
                    if due is not None and token.token_id in unavailable and not due(token):
                        continue
                    health = self._query_health.get((token.market_id, token.condition_id))
                    if check_resolution and health is not None:
                        health["pending"] = True
                        health["lastAttemptAt"] = datetime.now(timezone.utc).isoformat()
                        status = self.market.resolution_status
                        status["lastAttemptAt"] = health["lastAttemptAt"]
                        status["pendingQueryCount"] += 1
                    try:
                        raw = await self.market.get(f"{GAMMA}/markets/{token.market_id}")
                        observe = getattr(self.market, "observe_market_availability", None)
                        if observe is not None and r.store.generation == generation:
                            await observe(raw, token)
                        if check_resolution:
                            peers = (
                                r.tokens[tid] for tid in r.condition_token_ids(token.condition_id)
                            )
                            payouts = resolution(raw, token, known_tokens=peers, mode=r.mode)
                            if payouts is not None and r.store.generation == generation:
                                self.identify(token, payouts)
                                enqueue_claims()
                            if health is not None and r.store.generation == generation:
                                recovered = health["error"] is not None
                                health.update(
                                    lastSuccessAt=datetime.now(timezone.utc).isoformat(),
                                    failureSince=None,
                                    error=None,
                                    failures=0,
                                )
                                if recovered:
                                    self._publish_query_health()
                    except Exception as exc:
                        if (
                            isinstance(exc, httpx.HTTPStatusError)
                            and exc.response.status_code == 429
                            and str(exc.request.url).startswith(f"{GAMMA}/markets/")
                        ):
                            # Let in-flight reads finish. Do not turn a server
                            # cooldown into hundreds of synthetic failures or
                            # delay the next round's already identified claims.
                            self._limited_round = True
                        failed = getattr(self.market, "availability_refresh_failed", None)
                        if failed is not None and r.store.generation == generation:
                            failed(token)
                        if check_resolution and r.store.generation == generation:
                            r.store.put("settlement_error", type(exc).__name__)
                            if health is not None and r.store.generation == generation:
                                health["failureSince"] = (
                                    health["failureSince"] or datetime.now(timezone.utc).isoformat()
                                )
                                health["error"] = type(exc).__name__
                                health["failures"] += 1
                                self._publish_query_health()
                    finally:
                        if health is not None and r.store.generation == generation:
                            health["pending"] = False
                            status = self.market.resolution_status
                            status["pendingQueryCount"] = max(0, status["pendingQueryCount"] - 1)

            queries = [
                asyncio.create_task(query_resolutions()) for _ in range(RESOLUTION_CONCURRENCY)
            ]
            worker = asyncio.create_task(advance_claims())
            try:
                await asyncio.gather(*queries)
                claims.put_nowait((3, 0, None))
                await worker
            finally:
                for task in [*queries, worker]:
                    task.cancel()
                await asyncio.gather(*queries, worker, return_exceptions=True)
            if r.store.generation == generation:
                self._watch_queries(
                    [token for token in owned if token.condition_id not in r.business["claims"]],
                    generation,
                )
                if not any(row["error"] for row in self._query_health.values()):
                    r.store.put("settlement_error", None)
        finally:
            self.busy = False
