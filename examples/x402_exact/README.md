# Xian x402 Exact Example

This example shows a native-Xian x402-style paid HTTP request:

1. the seller API returns `402 Payment Required`
2. the registered buyer signs one currency permit bound to the exact purchase
3. the seller/facilitator settles through `con_x402_settlement`
4. the seller returns the resource with `PAYMENT-RESPONSE`

## Environment

```bash
export XIAN_NODE_URL=http://127.0.0.1:26657
export XIAN_CHAIN_ID=x402-exact-local-1
export XIAN_WALLET_PRIVATE_KEY=<seller-or-facilitator-private-key>
export XIAN_X402_PAY_TO=<seller-public-key>
export XIAN_X402_AMOUNT=0.001
export XIAN_X402_CONTRACT=con_x402_settlement
```

Use a chain with the current `currency.permit` and a funded registered buyer.
The example service key above is for a migration network that accepts it.
For strict accounts set `XIAN_ACTIVE_BACKUP` to the encrypted active backup
for each signing process. Enter its password at the prompt. The buyer always
needs an active backup and reads its account record and permit nonce from the node.

## Run

Deploy the settlement contract:

```bash
uv run --extra hybrid python -m examples.x402_exact.admin_job
```

Run the paid API:

```bash
uv run --extra app --extra hybrid uvicorn examples.x402_exact.paid_api_service:app --reload --app-dir .
```

Buy the protected resource:

```bash
export XIAN_X402_RESOURCE_URL=http://127.0.0.1:8000/data
unset XIAN_WALLET_PRIVATE_KEY
export XIAN_ACTIVE_BACKUP=/path/to/buyer-active.json
uv run --extra hybrid python -m examples.x402_exact.buyer_client
```

`x402_request` pays a `402 Payment Required` challenge only within terms the
buyer states up front: `chain_id`, `asset` (token contract),
`settlement_contract` (the contract the signed permit lets spend the token)
and `max_amount` are required, and `pay_to` can pin the recipient. The server
chooses which options it offers; the client signs the first option inside those
terms and raises `ValueError` without signing anything if none matches. The
same check is available as `XianX402PaymentExpectation` for custom clients.

The same primitives are also exposed by
`examples.x402_exact.facilitator_service` as `/verify` and `/settle`
endpoints for services that want a separate facilitator process.
