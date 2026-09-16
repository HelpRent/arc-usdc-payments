"""What both flows need to know about Arc. Standard library only.

Arc mainnet is chain 5042, and USDC is its native gas token. The one balance has
two interfaces: native, in 18 decimals, and an ERC-20 view at 0x3600...0000, in
6. Everything below that touches an amount says which of the two it means.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from decimal import Decimal

CHAIN_ID = 5042
NETWORK = f"eip155:{CHAIN_ID}"                                 # CAIP-2, as x402 spells it
RPC_URL = os.getenv("ARC_RPC_URL", "https://rpc.mainnet.arc.io")
USDC = "0x3600000000000000000000000000000000000000"            # ERC-20 view, 6 decimals
# EIP-7708: every USDC movement, native or ERC-20, logs one Transfer from here, in
# 18 decimals. An ERC-20 transfer() ALSO logs the contract's own 6-decimal
# Transfer. Read this emitter only and each payment is seen exactly once.
SYSTEM_EMITTER = "0xffffFFFfFFffffffffffffffFfFFFfffFFFfFFfE"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
NATIVE_PER_UNIT = 10 ** 12                                     # 18-decimal wei per 6-decimal unit
MIN_FEE_WEI = 20 * 10 ** 9                                     # Arc silently drops maxFeePerGas < 20 gwei
EXPLORER = "https://explorer.arc.io"

GATEWAY_API = os.getenv("ARC_GATEWAY_API", "https://gateway-api.circle.com/v1")
GATEWAY_DOMAIN = 26                                            # Gateway's id for Arc, not the EVM chain id

# Named, because Circle Gateway (and many bot filters) answer 403 to urllib's
# default "Python-urllib/3.x". Measured 2026-09-16.
USER_AGENT = "arc-usdc-payments/1.0"


def http_json(url: str, body: dict | None = None, timeout: int = 30) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def rpc(method: str, params: list):
    out = http_json(RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if "error" in out:
        raise RuntimeError(f"arc {method}: {out['error'].get('message', out['error'])}")
    return out["result"]


def word(value) -> str:
    """One ABI word: an address or an integer, left-padded to 32 bytes."""
    if isinstance(value, str):
        return value.lower().removeprefix("0x").rjust(64, "0")
    return format(value, "x").rjust(64, "0")


def usdc_balance(address: str) -> int:
    """ERC-20 view of the balance, in 6-decimal units."""
    return int(rpc("eth_call", [{"to": USDC, "data": "0x70a08231" + word(address)}, "latest"]), 16)


def human(units: int) -> str:
    return f"{Decimal(units) / 10**6:f} USDC"


# --- Circle Gateway ----------------------------------------------------------------

def gateway_kind() -> dict:
    """Gateway's own x402 listing for Arc: the GatewayWallet contract, the EIP-712
    domain and the minimum signature lifetime. Read, never hardcoded."""
    for row in http_json(f"{GATEWAY_API}/x402/supported").get("kinds", []):
        extra = row.get("extra") or {}
        if row.get("network") == NETWORK and extra.get("name") == "GatewayWalletBatched":
            return row
    return {}


def gateway_balance(address: str) -> dict:
    """{'balance': '0.03', 'pendingBatch': '0', ...} for this depositor on Arc."""
    out = http_json(f"{GATEWAY_API}/balances", {
        "token": "USDC", "sources": [{"domain": GATEWAY_DOMAIN, "depositor": address}]})
    return (out.get("balances") or [{}])[0]


# --- sending a transaction ---------------------------------------------------------

def send(key: str, to: str, data: str) -> str:
    """Sign locally, send, wait for the receipt. Gas is paid in USDC.

    `to` is checksummed first: eth-account refuses an all-lowercase address
    ("Transaction had invalid fields"), and Gateway lists its contract in
    lowercase. That exact mismatch broke a deposit between approve and deposit.
    """
    from eth_account import Account
    from eth_utils import to_checksum_address

    acct = Account.from_key(key)
    to = to_checksum_address(to)
    base_fee = int(rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
    try:
        tip = int(rpc("eth_maxPriorityFeePerGas", []), 16)
    except RuntimeError:
        tip = 10 ** 9
    tx = {"type": 2, "chainId": CHAIN_ID, "to": to, "value": 0, "data": data,
          "nonce": int(rpc("eth_getTransactionCount", [acct.address, "pending"]), 16),
          "maxPriorityFeePerGas": tip,
          "maxFeePerGas": max(2 * base_fee + tip, MIN_FEE_WEI + tip)}
    tx["gas"] = int(rpc("eth_estimateGas", [{"from": acct.address, "to": to, "data": data}]), 16) * 13 // 10
    signed = acct.sign_transaction(tx)
    raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
    tx_hash = rpc("eth_sendRawTransaction", ["0x" + raw.hex().removeprefix("0x")])
    for _ in range(90):
        receipt = rpc("eth_getTransactionReceipt", [tx_hash])
        if receipt:
            if int(receipt["status"], 16) != 1:
                raise RuntimeError(f"reverted: {EXPLORER}/tx/{tx_hash}")
            return tx_hash
        time.sleep(2)
    raise RuntimeError(f"not mined in 3 minutes: {EXPLORER}/tx/{tx_hash}")


def erc20_transfer_data(to: str, units: int) -> str:
    return "0xa9059cbb" + word(to) + word(units)


# --- reading payments ----------------------------------------------------------------

def transfer_from_log(log: dict, pay_to: str) -> dict | None:
    """A system Transfer into `pay_to`, as 6-decimal units, or None.

    `exact` is False when the 18-decimal value does not divide into whole
    micro-USDC: nobody was quoted a price like that, so it matches nothing.
    """
    try:
        if log["address"].lower() != SYSTEM_EMITTER.lower():
            return None
        topics = log["topics"]
        if topics[0] != TRANSFER_TOPIC or topics[2].lower() != "0x" + word(pay_to):
            return None
        units, rest = divmod(int(log["data"], 16), NATIVE_PER_UNIT)
    except (KeyError, IndexError, ValueError, AttributeError):
        return None
    return {"tx_hash": log.get("transactionHash", ""), "units": units, "exact": rest == 0,
            "from": "0x" + topics[1][-40:], "block": int(log.get("blockNumber", "0x0"), 16)}


def transfers_to(pay_to: str, from_block: int, to_block: int) -> list:
    """rpc.mainnet.arc.io serves eth_getLogs over at most ~10,000 blocks
    (measured); callers keep ranges well under that. A block is ~0.5 s."""
    logs = rpc("eth_getLogs", [{"fromBlock": hex(from_block), "toBlock": hex(to_block),
                                "address": SYSTEM_EMITTER,
                                "topics": [TRANSFER_TOPIC, None, "0x" + word(pay_to)]}]) or []
    return [t for t in (transfer_from_log(log, pay_to) for log in logs) if t]
