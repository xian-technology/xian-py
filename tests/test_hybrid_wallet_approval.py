"""Only the wallet approval domain may authenticate off-chain wallet proposal metadata."""

import pytest

pytest.importorskip("pqcrypto")
pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")


def test_wallet_approval_binds_digest_record_and_epoch():
    from xian_accounts.hybrid import AccountRecord, verify

    from xian_py.account_master import account_backup_from_master, create_account_master
    from xian_py.hybrid import HybridWallet, verify_wallet_approval

    master = create_account_master("wallet-test")
    backup = account_backup_from_master(master, "active")
    wallet = HybridWallet(backup)
    record = AccountRecord.from_dict(wallet.public_record)
    digest = "AB" * 32
    proof = wallet.sign_approval(digest)
    assert verify_wallet_approval(record, digest, proof)
    assert not verify_wallet_approval(record, "CC" * 32, proof)
    stale = AccountRecord(record.epoch + 1, record.active, record.recovery)
    assert not verify_wallet_approval(stale, digest, proof)
    assert not verify(record.active, record.epoch, bytes.fromhex(digest), bytes.fromhex(proof))
    with pytest.raises(ValueError):
        wallet.sign_approval("not a proposal ID")
    wallet.public_record["epoch"] = 42
    assert wallet.public_record["epoch"] == record.epoch
