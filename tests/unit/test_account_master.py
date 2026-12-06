import copy
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("pqcrypto")
pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from xian_accounts.hybrid import AccountRecord, verify

from xian_py import Wallet
from xian_py.account_master import (
    MasterAccountTransitionDraft,
    account_backup_from_master,
    create_account_master,
    export_account_master,
    import_account_master,
    read_account_credential,
    validate_account_master,
)
from xian_py.hybrid import AccountTransitionDraft, HybridWallet, validate_backup
from xian_py.transaction import canonical_json

PASSWORD = "long enough password"
SENDER = Wallet("23" * 32).public_key


def payload(draft, operation="enroll"):
    return dict(
        sender=SENDER,
        chain_id="local-test",
        nonce=0,
        chi_supplied=1000,
        contract="_accounts",
        function=operation,
        kwargs={"record": draft.active["record"]},
    )


@pytest.mark.parametrize("operation", ["rotate", "recover"])
def test_single_backup_gate_mutation_and_recovery(operation):
    old = MasterAccountTransitionDraft("local-test", SENDER, 0)
    with pytest.raises(ValueError, match="master"):
        old.sign(payload(old), "23" * 32)
    with pytest.raises(ValueError, match="password"):
        old.export_master_backup("")
    file = old.export_master_backup(PASSWORD)
    old.verify_master_backup(file, PASSWORD)
    tx = old.sign(payload(old), "23" * 32)
    assert verify(
        AccountRecord.from_dict(old.active["record"]).active,
        0,
        canonical_json(tx["payload"]).encode(),
        bytes.fromhex(tx["metadata"]["auth"]["active_proof"]),
        role="new_active",
    )
    master = import_account_master(file, PASSWORD)
    next_draft = MasterAccountTransitionDraft("local-test", SENDER, 1)
    next_draft.verify_master_backup(next_draft.export_master_backup(PASSWORD), PASSWORD)
    with pytest.raises(ValueError, match="authority"):
        next_draft.sign(payload(next_draft, operation), old.active)
    tx = next_draft.sign(
        payload(next_draft, operation), account_backup_from_master(master, "recovery")
    )
    assert verify(
        AccountRecord.from_dict(master["record"]).recovery,
        0,
        canonical_json(tx["payload"]).encode(),
        bytes.fromhex(tx["metadata"]["auth"]["signature"]),
        role="authority",
    )
    assert HybridWallet(next_draft.active).public_key == SENDER
    assert next_draft.active["record"] != old.active["record"]
    plaintext = canonical_json(master)
    with pytest.raises(ValueError):
        import_account_master(plaintext, PASSWORD)
    with pytest.raises(ValueError):
        read_account_credential(plaintext, PASSWORD, "recovery")
    with pytest.raises(ValueError):
        read_account_credential(canonical_json(old.recovery), PASSWORD, "recovery")
    with pytest.raises(ValueError, match="encrypted"):
        old.verify_master_backup(plaintext, PASSWORD)
    assert not old.ready
    old.verify_master_backup(file, PASSWORD)
    old.active["sender"] = "ff" * 32
    assert not old.ready


def test_context_separation_and_version_confusion():
    m = create_account_master("local-test", SENDER, 7, seed="01" * 32)
    a, r = (account_backup_from_master(m, role) for role in ("active", "recovery"))
    assert len(set([*a["secret"].values(), *r["secret"].values()])) == 4
    for chain, sender, epoch in [
        ("other", SENDER, 7),
        ("local-test", "aa" * 32, 7),
        ("local-test", SENDER, 8),
    ]:
        assert (
            create_account_master(chain, sender, epoch, seed=m["master_seed"])["record"]
            != m["record"]
        )
    with pytest.raises(ValueError):
        validate_backup({**a, "version": 1})
    for field, value in [("version", True), ("sender", SENDER.upper()), ("master_seed", "02" * 32)]:
        bad = copy.deepcopy(m)
        bad[field] = value
        with pytest.raises(ValueError):
            validate_account_master(bad)


def test_encryption_and_older_backup_imports():
    m = create_account_master("local-test", SENDER, 0)
    encrypted = export_account_master(m, "long enough password")
    assert import_account_master(encrypted, "long enough password") == m
    with pytest.raises(Exception):
        import_account_master(encrypted, "wrong password")
    bad = json.loads(encrypted)
    bad["iterations"] = 10**9
    with pytest.raises(ValueError):
        import_account_master(json.dumps(bad), "long enough password")
    old = AccountTransitionDraft("local-test", SENDER, 0)
    file = old.export_backup("recovery", "long enough password")
    assert read_account_credential(file, "long enough password", "recovery") == old.recovery
    with pytest.raises(ValueError, match="role"):
        read_account_credential(file, "long enough password", "active")


@pytest.mark.skipif(not os.environ.get("XIAN_JS_CLIENT"), reason="explicit sibling SDK conformance")
@pytest.mark.parametrize("chain,epoch", [("local-test", 7), ("local-α-🔑", 2**64 - 1)])
def test_python_javascript_determinism_encryption_and_signature_interop(chain, epoch):
    module = Path(os.environ["XIAN_JS_CLIENT"]).as_uri()
    master = create_account_master(chain, SENDER, epoch, seed="01" * 32)
    encrypted = export_account_master(master, "long enough password")
    script = f"""import {{ createAccountMaster, importAccountMaster, exportAccountMaster, accountBackupFromMaster,
      canonicalAccountJson, HybridAccountSigner }} from {json.dumps(module)};
      import {{readFileSync}} from 'node:fs';
      const master = await importAccountMaster(readFileSync(0,'utf8'), 'long enough password');
      const generated = createAccountMaster(master.chain_id,master.sender,master.record.epoch,'01'.repeat(32));
      if(canonicalAccountJson(master)!==canonicalAccountJson(generated)) throw Error('derivation mismatch');
      const a = accountBackupFromMaster(master,'active');
      const tx = new HybridAccountSigner(a).signTransaction({{payload: {{sender:master.sender,chain_id:master.chain_id,nonce:0,
        chi_supplied:1000,contract:'currency',function:'transfer',kwargs:{{to:'ff'.repeat(32),amount:1}}}}}});
      console.log(canonicalAccountJson({{file: await exportAccountMaster(master,'long enough password'),tx}}));"""
    result = json.loads(
        subprocess.check_output(
            ["node", "--input-type=module", "-e", script], input=encrypted, text=True
        )
    )
    assert import_account_master(result["file"], "long enough password") == master
    tx = result["tx"]
    assert verify(
        AccountRecord.from_dict(master["record"]).active,
        epoch,
        canonical_json(tx["payload"]).encode(),
        bytes.fromhex(tx["metadata"]["auth"]["signature"]),
    )
    # Stable cross-SDK fingerprint, usable by other implementations.
    if chain == "local-test":
        assert (
            hashlib.sha256(canonical_json(master).encode()).hexdigest()
            == "81216d19902e3c8d451412a802b9d2e4504e8c0f74ee113b346d1dce36e4f284"
        )


def test_create_account_uses_both_proofs_and_restorable_address():
    draft = MasterAccountTransitionDraft.create("local-test")
    file = draft.export_master_backup(PASSWORD)
    draft.verify_master_backup(file, PASSWORD)
    master = import_account_master(file, PASSWORD)
    assert master["version"] == 2
    assert account_backup_from_master(master, "active") == draft.active
    tx = draft.sign({**payload(draft, "create"), "sender": draft.active["sender"]})
    auth = tx["metadata"]["auth"]
    assert set(auth) == {"scheme", "signature", "recovery_proof"}
    assert auth["scheme"] == "xian_account_create_v1"
    keys = AccountRecord.from_dict(master["record"])
    message = canonical_json(tx["payload"]).encode()
    assert verify(keys.active, 0, message, bytes.fromhex(auth["signature"]), role="new_active")
    assert verify(
        keys.recovery, 0, message, bytes.fromhex(auth["recovery_proof"]), role="new_recovery"
    )
    with pytest.raises(ValueError):
        validate_account_master({**master, "sender": "ff" * 32})


@pytest.mark.skipif(not os.environ.get("XIAN_JS_CLIENT"), reason="explicit sibling SDK conformance")
def test_native_account_address_proofs_and_prepared_transaction_bytes_match_javascript():
    from decimal import Decimal

    from xian_py.transaction import create_tx, prepare_transaction

    master = create_account_master("local-test", seed="01" * 32)
    assert master["sender"] == "c07bc54f6357ec4f87da53a52688b53d5931cae329d9ebd5f4d7015088df8f9d"
    active = account_backup_from_master(master, "active")
    kwargs = {"items": {"😀": "UTF-8", "10": b"\x00\xff", "2": 2**80, "fee": Decimal("1.5")}}
    p = dict(
        sender=master["sender"],
        chain_id="local-test",
        nonce=1,
        chi_supplied=200,
        contract="con_probe",
        function="run",
        kwargs=kwargs,
    )
    signed = create_tx(p, HybridWallet(active))
    prepared = prepare_transaction(signed)
    module = Path(os.environ["XIAN_JS_CLIENT"]).as_uri()
    script = f"""import {{ XianClient, createAccountMaster, accountBackupFromMaster, HybridAccountSigner,
      fixed, prepareTransaction, verifyAccountAuthorization }} from {json.dumps(module)};
    import {{readFileSync}} from 'node:fs';
    const tx=JSON.parse(readFileSync(0,'utf8'));
    const master=createAccountMaster('local-test',undefined,0,'01'.repeat(32));
    if (master.sender!==tx.payload.sender || !verifyAccountAuthorization(master.record.active,0,tx.payload,
      tx.metadata.auth.signature)) throw Error('Python authorization mismatch');
    const client=new XianClient({{ rpcUrl:'http://127.0.0.1:26657' }});
    const kwargs={{items:{{'😀':'UTF-8','10':new Uint8Array([0,255]),'2':2n**80n, fee:fixed('1.5')}}}};
    const js=await client.signTx({{ payload:{{...tx.payload, kwargs}} }},
      new HybridAccountSigner(accountBackupFromMaster(master,'active')));
    const wire=prepareTransaction(js);
    console.log(JSON.stringify({{python:prepareTransaction(tx).txHash, js:wire.json, hash:wire.txHash}}));
    """
    result = json.loads(
        subprocess.check_output(
            ["node", "--input-type=module", "-e", script], input=prepared.json_bytes
        )
    )
    assert result["python"] == prepared.tx_hash
    js_tx = json.loads(result["js"])
    assert js_tx["payload"] == signed["payload"]
    assert prepare_transaction(js_tx).tx_hash == result["hash"]
    assert verify(
        AccountRecord.from_dict(master["record"]).active,
        0,
        canonical_json(js_tx["payload"]).encode(),
        bytes.fromhex(js_tx["metadata"]["auth"]["signature"]),
    )
