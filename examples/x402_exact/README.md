# Xian x402 Exact Example

This example accepts native XIAN or any XSC-006 fungible token that transfers the exact quoted amount.

1. the seller API returns `402 Payment Required`
2. the registered buyer signs one token permit bound to the exact purchase
3. the seller/facilitator settles through `con_x402_settlement`
4. the seller returns the resource with `PAYMENT-RESPONSE`

## Environment

```bash
export XIAN_NODE_URL=http://127.0.0.1:26657
export XIAN_CHAIN_ID=x402-exact-local-1
export XIAN_WALLET_PRIVATE_KEY=<seller-or-facilitator-private-key>
export XIAN_X402_PAY_TO=<seller-public-key>
export XIAN_X402_TOKEN=currency
export XIAN_X402_AMOUNT=0.001
export XIAN_X402_CONTRACT=con_x402_settlement
```

Set `XIAN_X402_TOKEN` on both the seller and buyer to the deployed token
contract name, for example `con_shop`. The default is `currency`. The price
uses the selected token's units. A factory token needs `enable_permits=True`
at creation. Directly deployed tokens with the same interface work too.

Use a funded registered buyer. The facilitator pays the transaction fee
in XIAN even when the buyer pays in another token.
The example service key above is for a migration network that accepts it.
For strict accounts set `XIAN_ACTIVE_BACKUP` to the encrypted active backup
for each signing process. Enter its password at the prompt. The buyer always
needs an active backup and reads its account record and permit nonce from the node.

## Run

Deploy the current settlement contract once for all accepted tokens.
For an existing deployment, configure the new settlement address in both
clients. Check the deployed token interface before signing.

```python
from xian_py import supports_x402_token

supported = await supports_x402_token(
    client, asset="con_shop", settlement_contract="con_x402_settlement"
)
```

The check inspects `permit`, `transfer_from` and `balance_of`. Choose a token
whose implementation you trust. Payment succeeds only when the payer's debit
and seller's credit both match the signed amount. A failed transfer rolls back
the permit and the payment record.

Deploy with the admin command.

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

Read the next nonce from the selected token's `permit_nonces[owner]`.
The settlement contract records `payments[token_contract, payment_id]`.
Include both values in lookups. Retry a request with the same signed payload
to reuse the seller's cached response.

The same primitives are also exposed by
`examples.x402_exact.facilitator_service` as `/verify` and `/settle`
endpoints for services that want a separate facilitator process.
