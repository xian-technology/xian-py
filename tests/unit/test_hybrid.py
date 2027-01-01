import json
import os
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("pqcrypto")
pytest.importorskip("cryptography")

from xian_accounts.hybrid import AccountRecord, verify

from xian_py import MAX_RESPONSE_BYTES, Wallet, Xian
from xian_py.account import AccountWallet
from xian_py.account_master import account_backup_from_master
from xian_py.hybrid import AccountTransitionDraft, HybridWallet, decrypt_backup, encrypt_backup
from xian_py.transaction import canonical_json, create_tx, prepare_transaction

PASSWORD = "correct horse battery staple"


def verified(sender, epoch=0):
    draft = AccountTransitionDraft("local-test", sender, epoch)
    for role in ("active", "recovery"):
        draft.verify_backup(role, draft.export_backup(role, PASSWORD), PASSWORD)
    return draft


def payload(draft, operation="enroll"):
    return dict(
        chain_id="local-test",
        sender=draft.active["sender"],
        nonce=0,
        chi_supplied=1000,
        contract="_accounts",
        function=operation,
        kwargs={"record": draft.active["record"]},
    )


def known():
    """The backup of a new account and its signer, once the network has its keys."""
    backup = account_backup_from_master(AccountWallet.generate().master("local-test"), "active")
    return backup, HybridWallet(backup).for_record(backup["record"])


def transfer(sender):
    return dict(
        chain_id="local-test",
        sender=sender,
        nonce=0,
        chi_supplied=1000,
        contract="currency",
        function="transfer",
        kwargs={"amount": 1},
    )


def test_backup_verification_and_mismatches():
    wallet = Wallet("23" * 32)
    draft = AccountTransitionDraft("local-test", wallet.public_key, 0)
    with pytest.raises(ValueError, match="both"):
        draft.sign(payload(draft), wallet.private_key)
    active = draft.export_backup("active", PASSWORD)
    with pytest.raises(ValueError):
        draft.verify_backup("recovery", active, PASSWORD)
    with pytest.raises(Exception):
        draft.verify_backup("active", active, "wrong password")
    draft.verify_backup("active", active, PASSWORD)
    assert not draft.ready
    draft.verify_backup("recovery", draft.export_backup("recovery", PASSWORD), PASSWORD)
    tx = draft.sign(payload(draft), wallet.private_key)
    record = AccountRecord.from_dict(draft.active["record"])
    assert verify(
        record.active,
        0,
        canonical_json(tx["payload"]).encode(),
        bytes.fromhex(tx["metadata"]["auth"]["active_proof"]),
        role="new_active",
    )
    draft.active["sender"] = "ff" * 32
    assert not draft.ready


def test_recovery_and_sdk_spend_keep_identity_without_old_seed():
    sender = Wallet("23" * 32).public_key
    old, new = verified(sender), verified(sender, 1)
    recovery = decrypt_backup(old.export_backup("recovery", PASSWORD), PASSWORD)
    tx = new.sign(payload(new, "recover"), recovery)
    record = AccountRecord.from_dict(old.active["record"])
    assert verify(
        record.recovery,
        0,
        canonical_json(tx["payload"]).encode(),
        bytes.fromhex(tx["metadata"]["auth"]["signature"]),
        role="authority",
    )
    wallet = HybridWallet(decrypt_backup(new.export_backup("active", PASSWORD), PASSWORD))
    assert (
        Xian("http://127.0.0.1:26657", chain_id="local-test", wallet=wallet).wallet.public_key
        == sender
    )
    spend = create_tx(
        {
            **payload(new),
            "contract": "currency",
            "function": "transfer",
            "kwargs": {"to": "ff" * 32, "amount": {"__fixed__": "1.5"}},
        },
        wallet,
    )
    assert spend["payload"]["sender"] == sender
    record = AccountRecord.from_dict(new.active["record"])
    assert verify(
        record.active,
        1,
        canonical_json(spend["payload"]).encode(),
        bytes.fromhex(spend["metadata"]["auth"]["signature"]),
    )
    assert prepare_transaction(spend).rpc_hex
    with pytest.raises(ValueError, match="cannot spend"):
        HybridWallet(recovery)


@pytest.mark.skipif(not os.environ.get("XIAN_JS_CLIENT"), reason="optional sibling SDK conformance")
def test_portable_backup_both_directions():
    module = Path(os.environ["XIAN_JS_CLIENT"]).as_uri()
    backup = verified(Wallet("23" * 32).public_key).active
    script = f"""import {{decryptAccountBackup, encryptAccountBackup, HybridAccountSigner, canonicalAccountJson}} from {json.dumps(module)};
import {{readFileSync}} from 'node:fs';
const b=await decryptAccountBackup(readFileSync(0,'utf8'),{json.dumps(PASSWORD)});
console.log(await encryptAccountBackup(b,{json.dumps(PASSWORD)}));"""
    output = subprocess.check_output(
        ["node", "--input-type=module", "-e", script],
        input=encrypt_backup(backup, PASSWORD),
        text=True,
    )
    assert decrypt_backup(output, PASSWORD) == backup


def test_direct_hybrid_wallet_signs_v2_numeric_wire():
    from decimal import Decimal

    wallet = AccountWallet.generate().on_chain("local-test")
    tx = wallet.sign_transaction(
        {
            **transfer(wallet.public_key),
            "contract": "con_probe",
            "function": "run",
            "kwargs": {"amount": Decimal("1.5"), "n": 2**80, "tag": b"\x00\xff"},
        }
    )
    assert tx["payload"]["kwargs"] == {
        "amount": {"__fixed__": "1.5"},
        "n": {"__big_int__": str(2**80)},
        "tag": {"__bytes__": "00ff"},
    }
    assert verify(
        AccountRecord.from_dict(wallet.public_record).active,
        0,
        canonical_json(tx["payload"]).encode(),
        bytes.fromhex(tx["metadata"]["auth"]["signature"]),
        role="opening",
    )


def test_strict_spend_wire_roundtrip_policy_and_receipt():
    from base64 import b64encode
    from hashlib import sha256

    from xian_py.transaction import decode_dict

    backup, wallet = known()
    p = transfer(wallet.public_key)
    tx = create_tx(p, wallet)
    prep = prepare_transaction(tx)
    assert tx["metadata"]["tx_format"] == "xian_account_v2"
    raw = (
        b"XIAN\x01"
        + bytes.fromhex(tx["metadata"]["auth"]["signature"])
        + canonical_json(p).encode()
    )
    assert prep.submitted_bytes == raw
    assert prep.tx_hash == sha256(raw).hexdigest().upper()
    assert prepare_transaction(prep.json_bytes.decode()) == prep
    assert decode_dict(b64encode(raw).decode()) == tx
    for bad in (raw[:20], raw[:5] + b"!" + raw[6:], raw + b" "):
        with pytest.raises(ValueError):
            decode_dict(b64encode(bad).decode())
    old = dict(backup)
    del old["policy_version"]
    with pytest.raises(ValueError, match="policy"):
        create_tx(p, HybridWallet(old))
    assert (
        create_tx(p, HybridWallet(old, policy_version=1))["metadata"]["tx_format"]
        == "xian_account_v1"
    )
    with pytest.raises(ValueError, match="policy"):
        HybridWallet({**old, "policy_version": 8})


@pytest.mark.parametrize("prior_policy", [None, 1])
def test_online_wallet_upgrades_policy_and_posts_binary_body(prior_policy):
    import asyncio
    from base64 import b64decode
    from hashlib import sha256
    from unittest.mock import AsyncMock, patch

    from xian_py import XianAsync

    backup, _ = known()
    if prior_policy is None:
        del backup["policy_version"]
    else:
        backup["policy_version"] = prior_policy
    client = XianAsync("http://node", chain_id="local-test", wallet=HybridWallet(backup))

    async def rpc(method, url, **options):
        assert method == "POST" and url == "http://node/"
        body = options["request_kwargs"]["json"]
        assert body["method"] == "broadcast_tx_sync"
        raw = b64decode(body["params"]["tx"], validate=True)
        assert raw.startswith(b"XIAN\x01")
        return {"result": {"code": 0, "hash": sha256(raw).hexdigest().upper()}}

    async def send():
        try:
            return await client.send_tx("currency", "transfer", {"amount": 1}, chi=1000, nonce=2)
        finally:
            await client.close()

    query = AsyncMock(side_effect=[{"version": 2, "transition_chi": 1000}, backup["record"]])
    with (
        patch.object(client, "get_state", query),
        patch("xian_py.transaction.request_json_async", side_effect=rpc),
    ):
        assert asyncio.run(send()).admission == "accepted"
    assert [entry.args for entry in query.await_args_list] == [
        ("_accounts", "policy"),
        ("_accounts", "records", backup["sender"]),
    ]
    assert client.wallet.policy_version == 2


def test_opened_wallet_reuses_its_verified_signing_keys(monkeypatch):
    from nacl.exceptions import BadSignatureError

    backup, w = known()
    original = AccountRecord.from_dict(w.public_record)

    # Restored wallets must not repeat public-point admission on the hot path.
    def no_reimport(*args):
        raise ValueError("wallet reimported its keys while signing")

    monkeypatch.setattr(AccountRecord, "from_dict", no_reimport)
    backup["record"]["epoch"] += 1
    backup["secret"]["ed25519_seed"] = "ff" * 32
    p = transfer(w.public_key)
    for nonce in (0, 1):
        tx = create_tx({**p, "nonce": nonce}, w)
        assert verify(
            original.active,
            original.epoch,
            canonical_json(tx["payload"]).encode(),
            bytes.fromhex(tx["metadata"]["auth"]["signature"]),
        )
    with pytest.raises((ValueError, BadSignatureError)):
        w.sign_transaction({**p, "chain_id": "different"})


@pytest.mark.parametrize(
    "operation,tag,size", [("deposit", 1, 20281), ("pay", 2, 97241), ("withdraw", 3, 97742)]
)
def test_binary_native_payment_post_and_decode(operation, tag, size):
    import asyncio
    from base64 import b64encode
    from unittest.mock import patch

    from xian_py.transaction import broadcast_tx_wait_async, decode_dict

    _, wallet = known()
    record = b"XMP1" + bytes([tag]) + bytes(size - 5)
    p = {
        **transfer(wallet.public_key),
        "contract": "con_native_shielded_pool",
        "function": operation,
        "kwargs": {"record": b64encode(record).decode()},
    }
    tx = create_tx(p, wallet)
    prep = prepare_transaction(tx)
    prefix = b"XIAN\x01" + bytes.fromhex(tx["metadata"]["auth"]["signature"])
    expected = prefix + record + canonical_json(dict(p, kwargs={"record": ""})).encode()
    assert prep.submitted_bytes == expected
    assert decode_dict(b64encode(expected).decode()) == tx
    with pytest.raises(ValueError):
        decode_dict(b64encode(prefix + canonical_json(p).encode()).decode())
    with patch(
        "xian_py.transaction.request_json_async", return_value={"result": {"hash": prep.tx_hash}}
    ) as rpc:
        asyncio.run(broadcast_tx_wait_async("http://node", prep))
        rpc.assert_awaited_once_with(
            "POST",
            "http://node/broadcast_tx_sync",
            session=None,
            max_response_bytes=MAX_RESPONSE_BYTES,
            request_kwargs={
                "headers": {"Content-Type": "application/octet-stream"},
                "data": expected,
            },
        )
