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
    # The approval role is the only domain: the digest signed as a transaction
    # (or the same approval read as one) never crosses over.
    signed = bytes.fromhex(proof)
    digest_bytes = bytes.fromhex(digest)
    assert verify(record.active, record.epoch, digest_bytes, signed, role="wallet_approval")
    assert not verify(record.active, record.epoch, digest_bytes, signed)
    transaction = HybridWallet(backup)._sign_payload(digest_bytes).hex()
    assert not verify_wallet_approval(record, digest, transaction)
    with pytest.raises(ValueError):
        wallet.sign_approval("not a proposal ID")
    wallet.public_record["epoch"] = 42
    assert wallet.public_record["epoch"] == record.epoch


def test_v1_backup_upgrades_only_against_same_committed_record_and_cannot_downgrade():
    from xian_py.account_master import account_backup_from_master, create_account_master
    from xian_py.hybrid import HybridWallet, decrypt_backup

    backup = account_backup_from_master(
        create_account_master("chain", sender="ab" * 32, epoch=4, policy_version=1), "active"
    )
    wallet = HybridWallet(backup)
    current = {"version": 2, "transition_chi": 1000}
    with pytest.raises(ValueError, match="record"):
        wallet.with_committed_policy(current)
    with pytest.raises(ValueError, match="record"):
        wallet.with_committed_policy(current, {**wallet.public_record, "epoch": 5})
    upgraded = wallet.with_committed_policy(current, wallet.public_record)
    assert upgraded.policy_version == 2 and wallet.policy_version == backup["policy_version"] == 1
    assert decrypt_backup(
        upgraded.export_active_backup("test backup password"), "test backup password"
    ) == {**backup, "policy_version": 2}
    with pytest.raises(ValueError, match="downgrade"):
        upgraded.with_committed_policy(
            {"version": 1, "transition_chi": 1000, "enrollment_open": False}, wallet.public_record
        )


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"version": 1},
        {"version": 1, "transition_chi": 1, "enrollment_open": 0},
        {"version": False, "transition_chi": 1},
    ],
)
def test_committed_policy_shape_prevents_partial_legacy_fallback(value):
    from xian_py.hybrid import committed_policy_version

    with pytest.raises(ValueError):
        committed_policy_version(value)
