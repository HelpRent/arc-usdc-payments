"""
A paid HTTP endpoint that AI agents pay per request, in USDC on Arc, over x402.

    GET /quote                      -> 200 while the caller has free calls left
    GET /quote  (allowance spent)   -> 402 + PAYMENT-REQUIRED (the Arc offer)
    GET /quote  + PAYMENT-SIGNATURE -> 200 + PAYMENT-RESPONSE (Gateway transfer id)

Settlement goes through Circle Gateway nanopayments, the x402 facilitator that
settles Arc mainnet. The server holds no private key and sends nothing on chain.

    PAY_TO=0xYourAddress python agents/server.py              # settles at Gateway
    PAY_TO=0xYourAddress DRY_RUN=1 python agents/server.py    # verifies signatures locally

Standard library only; DRY_RUN needs eth-account for signature recovery.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import arc  # noqa: E402

X402_VERSION = 2
HDR_REQUIRED, HDR_SIGNATURE, HDR_RESPONSE = "PAYMENT-REQUIRED", "PAYMENT-SIGNATURE", "PAYMENT-RESPONSE"

PORT = int(os.getenv("PORT", "8402"))
PAY_TO = os.getenv("PAY_TO", "")
PRICE_UNITS = int(os.getenv("PRICE_UNITS", "10000"))            # 0.01 USDC, 6 decimals
CALLS_PER_PAYMENT = int(os.getenv("CALLS_PER_PAYMENT", "5000"))
FREE_CALLS_PER_DAY = int(os.getenv("FREE_CALLS_PER_DAY", "3"))
DRY_RUN = os.getenv("DRY_RUN", "") in ("1", "true", "yes")
# Circle's own example pads the seven-day minimum by 100 seconds.
VALIDITY_BUFFER = 100

# In-memory: a restart forgets everything. Production keeps these in a database.
_used_today = defaultdict(int)
_credit = defaultdict(int)
_spent_nonces: set = set()
_gateway_row: dict = {}


class Refused(Exception):
    pass


def b64(obj) -> str:
    # b64encode never wraps lines; a newline inside a header is request splitting.
    return base64.b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()


def unb64(value: str):
    try:
        return json.loads(base64.b64decode(value + "=" * (-len(value) % 4)))
    except Exception:
        return None


def resource_info(url: str) -> dict:
    # All three fields: Gateway rejects a resource without description or mimeType.
    return {"url": url, "description": "Median rent quote for one district.",
            "mimeType": "application/json"}


def requirements() -> dict:
    """The Arc entry, built from Gateway's own listing."""
    global _gateway_row
    if not _gateway_row:
        _gateway_row = arc.gateway_kind()
    extra = _gateway_row.get("extra") or {}
    if arc.USDC.lower() not in {a.get("address", "").lower() for a in extra.get("assets", [])}:
        raise Refused("Circle Gateway does not list USDC on Arc right now")
    return {
        "scheme": "exact",
        "network": arc.NETWORK,
        "amount": str(PRICE_UNITS),                  # a string: atomic units, never a float
        "asset": arc.USDC,
        "payTo": PAY_TO,
        # Gateway refuses authorizations valid for less than minValiditySeconds (7 days).
        "maxTimeoutSeconds": int(extra.get("minValiditySeconds", 0)) + VALIDITY_BUFFER,
        # The payer signs for GatewayWallet, not for the token.
        "extra": {"name": extra["name"], "version": extra["version"],
                  "verifyingContract": extra["verifyingContract"]},
    }


def challenge(url: str, error: str = "") -> str:
    return b64({"x402Version": X402_VERSION,
                "error": error or f"{HDR_SIGNATURE} header is required",
                "resource": resource_info(url),
                "accepts": [requirements()]})


def verify_locally(payment: dict, entry: dict) -> str:
    """DRY_RUN: recover the signer and check the authorization against the offer.
    Does not check the payer's Gateway balance; only Gateway can."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data

    auth = payment["payload"]["authorization"]
    if auth["to"].lower() != PAY_TO.lower():
        raise Refused("authorization pays someone else")
    if str(auth["value"]) != entry["amount"]:
        raise Refused("authorization is for the wrong amount")
    if int(auth["validBefore"]) - time.time() < entry["maxTimeoutSeconds"] - VALIDITY_BUFFER:
        raise Refused("authorization_validity_too_short")
    if auth["nonce"] in _spent_nonces:
        raise Refused("nonce_already_used")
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
        "domain": {"name": entry["extra"]["name"], "version": entry["extra"]["version"],
                   "chainId": arc.CHAIN_ID, "verifyingContract": entry["extra"]["verifyingContract"]},
        "message": {"from": auth["from"], "to": auth["to"], "value": int(auth["value"]),
                    "validAfter": int(auth["validAfter"]), "validBefore": int(auth["validBefore"]),
                    "nonce": bytes.fromhex(auth["nonce"][2:])},
    }
    signer = Account.recover_message(encode_typed_data(full_message=typed),
                                     signature=payment["payload"]["signature"])
    if signer.lower() != auth["from"].lower():
        raise Refused("invalid_signature")
    _spent_nonces.add(auth["nonce"])
    return signer


def settle(payment: dict, url: str) -> dict:
    """Gateway's /settle verifies the signature, locks the amount in the payer's
    Gateway balance and queues it for batched settlement on Arc, in one call.
    There is no separate /verify step: nothing is broadcast per payment."""
    entry = requirements()
    got = payment.get("accepted") or {}
    if any(str(got.get(k, "")).lower() != str(entry[k]).lower()
           for k in ("scheme", "network", "asset", "payTo")):
        raise Refused("the accepted block does not match this endpoint's offer")
    if DRY_RUN:
        return {"success": True, "transaction": "", "network": arc.NETWORK,
                "payer": verify_locally(payment, entry), "dryRun": True}
    # The spec lets a client omit `resource`; Gateway requires it. It is not
    # covered by the signature, so filling it in changes nothing the payer signed.
    body = {"x402Version": X402_VERSION,
            "paymentPayload": {**payment, "resource": payment.get("resource") or resource_info(url)},
            "paymentRequirements": entry}
    try:
        done = arc.http_json(f"{arc.GATEWAY_API}/x402/settle", body)
    except HTTPError as e:
        raise Refused(f"gateway rejected the request: {e.code} {e.read()[:200]!r}") from e
    if not done.get("success"):
        raise Refused(done.get("errorReason") or "settlement failed")
    return done


QUOTE = {"district": "Son Tra", "median_rent_vnd": 9_500_000, "sample": 214,
         "note": "Illustrative figures. This repository is about the payment, not the data."}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, body: dict, headers: dict | None = None):
        raw = json.dumps(body, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if not self.path.startswith("/quote"):
            return self._send(404, {"error": "try /quote"})
        caller, url = self.client_address[0], f"http://localhost:{PORT}/quote"
        if _used_today[caller] < FREE_CALLS_PER_DAY:
            _used_today[caller] += 1
            return self._send(200, QUOTE, {"X-RateLimit-Remaining":
                                           str(FREE_CALLS_PER_DAY - _used_today[caller])})
        if _credit[caller] > 0:
            _credit[caller] -= 1
            return self._send(200, QUOTE, {"X-Paid-Calls-Remaining": str(_credit[caller])})
        try:
            raw = self.headers.get(HDR_SIGNATURE)
            if not raw:
                return self._send(402, {"error": "payment required"}, {HDR_REQUIRED: challenge(url)})
            payment = unb64(raw)
            if payment is None:
                raise Refused(f"{HDR_SIGNATURE} is not base64 JSON")
            settlement = settle(payment, url)
        except Refused as e:
            receipt = b64({"success": False, "errorReason": str(e), "transaction": "",
                           "network": arc.NETWORK})
            return self._send(402, {"error": str(e)},
                              {HDR_REQUIRED: challenge(url, str(e)), HDR_RESPONSE: receipt})
        _credit[caller] += CALLS_PER_PAYMENT - 1     # this request is one of the calls bought
        return self._send(200, QUOTE, {HDR_RESPONSE: b64(settlement),
                                       "X-Paid-Calls-Remaining": str(_credit[caller])})


if __name__ == "__main__":
    if not PAY_TO:
        raise SystemExit("set PAY_TO to the address that receives payments")
    entry = requirements()
    print(f"x402 on Arc: http://localhost:{PORT}/quote")
    print(f"  price {arc.human(PRICE_UNITS)} for {CALLS_PER_PAYMENT} calls, to {PAY_TO}")
    print(f"  GatewayWallet {entry['extra']['verifyingContract']}, "
          f"signatures valid {entry['maxTimeoutSeconds']} s")
    print(f"  mode: {'DRY RUN, signatures verified locally' if DRY_RUN else 'settling at Circle Gateway'}\n")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
