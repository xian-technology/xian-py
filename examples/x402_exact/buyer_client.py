from __future__ import annotations

import asyncio

from examples.x402_exact.common import (
    chain_id,
    contract_name,
    paid_resource_url,
    pay_to,
    payment_amount,
    require_wallet,
    token_contract,
    xian_client,
)
from xian_py import supports_x402_token, x402_request


async def main() -> None:
    wallet = require_wallet()
    asset = token_contract()
    settlement = contract_name()
    async with xian_client(wallet) as client:
        policy = await client.get_state("_accounts", "policy")
        record = await client.get_state("_accounts", "records", wallet.public_key)
        if not record or not hasattr(wallet, "sign_permit"):
            raise ValueError("A registered buyer and XIAN_ACTIVE_BACKUP are required.")
        wallet = wallet.with_committed_policy(policy, record)
        if not await supports_x402_token(client, asset=asset, settlement_contract=settlement):
            raise ValueError("Payment requires an XSC-006 token with delegated transfers.")
        nonce = await client.get_state(asset, "permit_nonces", wallet.public_key)
    response = await x402_request(
        "GET",
        paid_resource_url(),
        wallet=wallet,
        permit_nonce=nonce or 0,
        pay_to=pay_to(),
        # Only an option within these buyer-side terms is ever signed.
        chain_id=chain_id(),
        asset=asset,
        settlement_contract=settlement,
        max_amount=payment_amount(),
    )
    print(f"status={response.status}")
    if response.payment_payload is not None:
        print(f"payment_id={response.payment_payload.payment_id}")
    if response.payment_response is not None:
        print(f"payment_response={response.payment_response}")
    print(response.text)


if __name__ == "__main__":
    asyncio.run(main())
