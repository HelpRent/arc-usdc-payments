"""
An agent that pays an x402 endpoint in USDC on Arc, through Circle Gateway.

    PAYER_KEY=0x... python agents/pay.py --url http://localhost:8402/quote
    PAYER_KEY=0x... python agents/pay.py --url https://helprentdanang.com/mcp/ --mcp

1. calls the endpoint until it answers 402 and reads the Arc offer;
2. if the payer's Gateway balance cannot cover it, deposits USDC into
   GatewayWallet on Arc (approve + deposit: the only on-chain step, gas in USDC);
3. signs EIP-3009 TransferWithAuthorization for the GatewayWalletBatched domain,
   valid for as long as the offer demands (seven days on mainnet);
4. repeats the same request with PAYMENT-SIGNATURE and prints the receipt.

The key is read from the environment only, and never leaves this machine: the
server receives a signature, Arc receives signed transactions.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import arc  # noqa: E402


def b64(obj) -> str:
    return base64.b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()


def unb64(value: str):
    return json.loads(base64.b64decode(value + "=" * (-len(value) % 4)))


def call(url: str, mcp: bool, signature: str | None = None):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode() if mcp else None
    headers = {"User-Agent": arc.USER_AGENT, "Content-Type": "application/json"}
    if signature:
        headers["PAYMENT-SIGNATURE"] = signature
    req = urllib.request.Request(url, data=body, headers=headers, method="POST" if mcp else "GET")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def ensure_deposit(key: str, offer: dict, deposit_units: int) -> None:
    from eth_account import Account
    from eth_utils import keccak

    address = Account.from_key(key).address
    need = int(offer["amount"])
    have = int(Decimal(arc.gateway_balance(address).get("balance") or "0") * 10**6)
    print(f"Gateway balance of {address}: {arc.human(have)}")
    if have >= need:
        return
    wallet = offer["extra"]["verifyingContract"]
    units = max(deposit_units, need)
    if arc.usdc_balance(address) <= units:
        raise SystemExit("not enough USDC on Arc for the deposit and its gas")
    allowed = int(arc.rpc("eth_call", [{"to": arc.USDC, "data": "0xdd62ed3e" + arc.word(address)
                                        + arc.word(wallet)}, "latest"]), 16)
    if allowed < units:
        tx = arc.send(key, arc.USDC, "0x095ea7b3" + arc.word(wallet) + arc.word(units))
        print(f"approve  {arc.EXPLORER}/tx/{tx}")
    # A plain transfer to GatewayWallet is NOT credited. Only deposit() is.
    data = "0x" + keccak(text="deposit(address,uint256)")[:4].hex() + arc.word(arc.USDC) + arc.word(units)
    tx = arc.send(key, wallet, data)
    print(f"deposit  {arc.EXPLORER}/tx/{tx}")
    for _ in range(30):
        have = int(Decimal(arc.gateway_balance(address).get("balance") or "0") * 10**6)
        if have >= need:
            print(f"credited by Gateway: {arc.human(have)}")
            return
        time.sleep(10)
    raise SystemExit("Gateway has not credited the deposit yet; run again in a few minutes")


def sign(key: str, offer: dict) -> dict:
    from eth_account import Account
    from eth_account.messages import encode_typed_data

    acct = Account.from_key(key)
    now = int(time.time())
    auth = {"from": acct.address, "to": offer["payTo"], "value": offer["amount"],
            "validAfter": str(now - 600),
            "validBefore": str(now + int(offer["maxTimeoutSeconds"]) + 600),
            "nonce": "0x" + secrets.token_hex(32)}
    typed = {
        "types": {
            "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                             {"name": "chainId", "type": "uint256"},
                             {"name": "verifyingContract", "type": "address"}],
            "TransferWithAuthorization": [
                {"name": "from", "type": "address"}, {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"}, {"name": "validAfter", "type": "uint256"},
                {"name": "validBefore", "type": "uint256"}, {"name": "nonce", "type": "bytes32"}],
        },
        "primaryType": "TransferWithAuthorization",
        # From the offer, never from constants: GatewayWalletBatched v1 and the
        # GatewayWallet address. Signing for the USDC contract gets invalid_signature.
        "domain": {"name": offer["extra"]["name"], "version": offer["extra"]["version"],
                   "chainId": int(offer["network"].split(":")[1]),
                   "verifyingContract": offer["extra"]["verifyingContract"]},
        "message": {"from": auth["from"], "to": auth["to"], "value": int(auth["value"]),
                    "validAfter": int(auth["validAfter"]), "validBefore": int(auth["validBefore"]),
                    "nonce": bytes.fromhex(auth["nonce"][2:])},
    }
    sig = acct.sign_message(encode_typed_data(full_message=typed)).signature.hex()
    return {"x402Version": 2, "accepted": offer,
            "payload": {"signature": sig if sig.startswith("0x") else "0x" + sig, "authorization": auth}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8402/quote")
    ap.add_argument("--mcp", action="store_true", help="the URL is an MCP endpoint (JSON-RPC POST)")
    ap.add_argument("--deposit", default="0.03", help="USDC to deposit into Gateway if short")
    ap.add_argument("--max-free", type=int, default=10)
    args = ap.parse_args()
    key = os.getenv("PAYER_KEY", "").strip()
    if not key:
        raise SystemExit("set PAYER_KEY in the environment (a wallet holding only test money)")

    for _ in range(args.max_free):
        status, headers, _ = call(args.url, args.mcp)
        if status == 402:
            break
    else:
        raise SystemExit("still inside the free allowance")
    challenge = unb64(headers["payment-required"])
    offer = next((a for a in challenge["accepts"] if a["network"] == arc.NETWORK), None)
    if not offer:
        raise SystemExit("this endpoint does not offer Arc: "
                         + ", ".join(a["network"] for a in challenge["accepts"]))
    print(f"offer: {arc.human(int(offer['amount']))} to {offer['payTo']} via GatewayWallet "
          f"{offer['extra']['verifyingContract']}")

    ensure_deposit(key, offer, int(Decimal(args.deposit) * 10**6))
    payment = sign(key, offer)
    payment["resource"] = challenge["resource"]
    status, headers, body = call(args.url, args.mcp, b64(payment))
    receipt = unb64(headers["payment-response"]) if "payment-response" in headers else {}
    print(f"paid request: HTTP {status}")
    print(f"receipt: {json.dumps(receipt)}")
    if status != 200:
        print(body.decode()[:300])
        return 1
    print(f"Gateway transfer {receipt.get('transaction')}; it lands on Arc in Gateway's next batch.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
