"""A permit is a contract proof for the token contract that verifies it."""

import pytest

pytest.importorskip("pqcrypto")

from xian_accounts.hybrid import (  # noqa: E402
    AUTH_BYTES,
    AccountRecord,
    contract_proof_payload,
    hex_bytes,
    verify,
)

from xian_py.permits import construct_permit_message  # noqa: E402

TERMS = {"spender": "con_shop", "amount": "1.5", "deadline": "2099-01-01 00:00:00", "nonce": 3}


def _wallet():
    from xian_py.account_master import account_backup_from_master, create_account_master
    from xian_py.hybrid import HybridWallet

    return HybridWallet(
        account_backup_from_master(
            create_account_master("xian-local-1", policy_version=2), "active"
        )
    )


def test_permit_is_signed_for_the_token_with_the_contract_proof_role():
    wallet = _wallet()
    record = AccountRecord.from_dict(wallet.public_record)
    signature = hex_bytes(wallet.sign_permit(token_contract="con_token", **TERMS), AUTH_BYTES)
    message = construct_permit_message(
        chain_id=wallet.chain_id,
        token_contract="con_token",
        owner=wallet.public_key,
        spender=TERMS["spender"],
        value=TERMS["amount"],
        deadline=TERMS["deadline"],
        nonce=TERMS["nonce"],
    )

    def proves(contract, role="contract_proof"):
        payload = contract_proof_payload(contract, wallet.public_key, message)
        return verify(record.active, record.epoch, payload, signature, role=role)

    assert proves("con_token")
    assert not proves("con_other")
    assert not proves("con_token", role="transaction")
