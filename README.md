# USDC payments on Arc, for AI agents and for people

Two ways to get paid in USDC on [Arc](https://arc.io) mainnet, extracted from a
product that runs them in production:

1. **Agents pay per request over x402.** An API answers `402 Payment Required`
   with an Arc offer; the agent signs an authorization and repeats the request.
   Settlement goes through **Circle Gateway nanopayments**, so nothing is sent on
   chain per call and nobody pays gas for it.
2. **People pay from their own wallet.** A checkout shows a QR; any wallet sends
   an ordinary USDC transfer on Arc; the checkout reads the chain and notices.
   No wallet connection, no processor.

Neither server holds a private key.

## Live in production

[HelpRent Da Nang](https://helprentdanang.com) is a long-term rental search for
Da Nang, Vietnam. It runs both flows on Arc mainnet, next to the same flows on
Base and Solana:

- **Agents:** a REST API and an MCP server ([docs](https://helprentdanang.com/for-agents/)).
  600 free calls a day, then 402 with offers on Base, Solana and Arc.
- **People:** renters buy a Search Pass, hosts top up their balance, by scanning
  a QR in USDC on Base, Solana or Arc.

Paid on Arc mainnet on 2026-09-16, from a test wallet, through the production site:

| Flow | What | Proof |
| --- | --- | --- |
| Person | renter buys a Search Pass, 0.10 USDC | [0xcea350…f047](https://explorer.arc.io/tx/0xcea350b86115a98a46d0ed3bf04e6c444871a5961abec7318ed2c769eea9f047) |
| Person | host tops up a balance, 0.10 USDC | [0x57a29d…ae3d](https://explorer.arc.io/tx/0x57a29d8925b592a986c43354dfe64c4c8545811286f9bcfa713334cc55feae3d) |
| Agent | deposit into Circle Gateway, 0.03 USDC (one-time) | [0x80cda1…8d23](https://explorer.arc.io/tx/0x80cda11541a7c9d2e7caf406403cf0794667c0407ad6b1e71af1fc07bb3b8d23) |
| Agent | x402 payment for 5,000 API calls, 0.01 USDC | Gateway transfer `5ea48b71-5cf4-4a31-a3b8-a6ae927e2a39`; batch-settled, the seller's Gateway balance shows 0.01 available |

The production code is a private Django service. This repository is the payment
layer of it, reduced to standard-library Python you can read in one sitting.

## Why Arc

USDC is Arc's gas token, so both flows need exactly one asset: the person pays
USDC and the gas in USDC, the agent's deposit is USDC and its gas is USDC. There
is no second token to hold, price or explain. The two checkout payments above
cost 0.0015 and 0.0010 USDC in gas. Circle Gateway settles x402 on Arc in
batches, so the agent pays with a signature and needs no gas at all after its
one deposit.

## Layout

```
arc.py               what both flows need: chain constants, RPC, Gateway, reading Transfer logs
agents/server.py     x402 paid endpoint, settles at Circle Gateway
agents/pay.py        an agent: deposit into Gateway once, sign, pay
people/checkout.py   QR checkout: unique amount, EIP-681 link, reads Arc for the transfer
people/pay.py        pays the checkout from a script, the way a wallet would
tests/               offline checks of decimals, counting, amounts and the offer
```

```bash
pip install -r requirements.txt
python -m unittest discover -s tests

# agents
PAY_TO=0xYourAddress python agents/server.py
PAYER_KEY=0x... python agents/pay.py --url http://localhost:8402/quote

# people
PAY_TO=0xYourAddress python people/checkout.py        # open http://localhost:8403/
PAYER_KEY=0x... python people/pay.py --price 0.10
```

Keys are read from the environment only. Use a wallet that holds test money.

## Flow 1: agents, x402 through Circle Gateway

```mermaid
sequenceDiagram
    participant A as Agent
    participant S as agents/server.py
    participant G as Circle Gateway
    participant C as Arc
    A->>C: once: approve + deposit USDC into GatewayWallet
    A->>S: GET /quote
    S-->>A: 402 + PAYMENT-REQUIRED (Arc offer from Gateway's listing)
    Note over A: signs EIP-3009 for GatewayWalletBatched,<br/>valid 7 days, no gas
    A->>S: GET /quote + PAYMENT-SIGNATURE
    S->>G: /v1/x402/settle
    G-->>S: transfer id (amount locked in the agent's Gateway balance)
    S-->>A: 200 + PAYMENT-RESPONSE + data
    G->>C: batched settlement
```

What differs from x402 on other EVM chains, all of it measured on mainnet:

- **The signature is for GatewayWallet, not for the token.** EIP-712 domain
  `GatewayWalletBatched` version `1`, `verifyingContract` the GatewayWallet
  contract. The server reads all three from Gateway's `/v1/x402/supported`
  rather than hardcoding them.
- **Seven days of validity, minimum.** Gateway refuses shorter authorizations
  with `authorization_validity_too_short`; the offer carries `maxTimeoutSeconds`
  604900.
- **Settle, no verify.** Gateway's `/settle` checks the signature and locks the
  amount in one call. A correct signature from an empty wallet gets
  `insufficient_balance`; a corrupted one, or one signed for the USDC contract,
  gets `invalid_signature`.
- **The receipt carries a transfer id, not a transaction hash.** The money
  reaches Arc in Gateway's next batch; the seller's balance shows it as
  `pendingBatch` until then.
- `paymentPayload.resource` is optional in the x402 spec and **required by
  Gateway**, with `url`, `description` and `mimeType`. The server fills it in; it
  is not covered by the signature.
- Only `deposit()` credits a Gateway balance. A plain transfer to GatewayWallet
  does not.

## Flow 2: people, a QR and an ordinary transfer

```mermaid
sequenceDiagram
    participant P as Person's wallet
    participant K as people/checkout.py
    participant C as Arc
    K-->>P: QR: ethereum:0x3600…0000@5042/transfer?address=…&uint256=100000
    P->>C: USDC transfer (gas in USDC)
    loop every 5 s while the page is open
        K->>C: eth_getLogs, system Transfer to PAY_TO
    end
    K-->>P: paid (one transfer grants one reservation)
```

- **The amount is the identifier.** Each open reservation gets a price no other
  one holds, one cent apart. No memo to forget, no address per payment.
- **Read the system emitter, and only it.** On Arc one ERC-20 `transfer()` logs
  two `Transfer` events: the USDC contract's in 6 decimals and the EIP-7708
  system emitter's (`0xffff…fffE`) in 18. A native send logs only the system
  one. Reading the system emitter sees both ways of paying, each once; it is
  what counted the two production payments above.
- **Decimals.** The QR asks for 6-decimal units on the ERC-20 interface
  (`0x3600…0000`). The log value is 18-decimal and is converted only when it
  divides exactly.
- A payer who closed the page posts the hash to `/confirm/<id>`; the receipt is
  read, the request is trusted for nothing.

## Things that cost time

- Circle Gateway, and many bot filters, answer **403 to urllib's default
  User-Agent**. Every request here names its own.
- eth-account **refuses to sign a transaction whose `to` is all lowercase**, and
  Gateway lists GatewayWallet in lowercase. `arc.send` checksums the address.
  This broke our first mainnet deposit between `approve` and `deposit`.
- Arc **silently drops** transactions with `maxFeePerGas` under 20 gwei.
- `rpc.mainnet.arc.io` serves `eth_getLogs` over **at most about 10,000 blocks**;
  a block is about half a second.

## Not here

- Persistence. Reservations, allowances and credits live in memory; production
  keeps them in a database with a unique index on the transaction.
- Withdrawing a Gateway balance, which is a signature by the owner of `PAY_TO`.
- Base and Solana. The same two flows on those chains, running at the same
  site: [x402-paid-endpoint](https://github.com/PaulBurgEth/x402-paid-endpoint)
  for Base, [solana-usdc-payments](https://github.com/PaulBurgEth/solana-usdc-payments)
  for Solana.

## Licence

MIT.
