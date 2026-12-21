"""Opt-in production hybrid account wallets and portable encrypted backups.

Import from this submodule. Install xian-tech-py[hybrid]. Network activation and
atomic custody persistence remain explicit responsibilities of the application.
"""

import copy
import hashlib
import json
import secrets
from functools import partial

from nacl.signing import SigningKey
from xian_accounts.hybrid import (
    CREATE_SCHEME,
    ENROLL_SCHEME,
    FRAME_TAG,
    SCHEME,
    TX_FORMAT,
    AccountRecord,
    PublicKeys,
    account_address,
    backend,
    contract_proof_payload,
    enrollment_transcript,
    exact_dict,
    hex_bytes,
    signing_transcript,
    verify,
)

from xian_py.config import DEFAULT_VM_PROFILE
from xian_py.permits import construct_permit_message
from xian_py.transaction import (
    canonical_json,
    normalize_transaction_payload,
    validated_signing_payload,
)

_AAD = b"XIAN-ACCOUNT-BACKUP\0v1"


def _pair():
    seed = secrets.token_bytes(32)
    public, private = backend().generate_keypair()
    return (
        PublicKeys(bytes(SigningKey(seed).verify_key), public),
        {"ed25519_seed": seed.hex(), "ml_dsa_65": private.hex()},
    )


def parse_policy_version(value):
    if type(value) not in (int, str) or value not in (1, 2, "1", "2"):
        raise ValueError("expected account policy version 1 or 2")
    return int(value)


def committed_policy_version(policy) -> int:
    if type(policy) is not dict or type(policy.get("version")) is not int:
        raise ValueError("missing account policy")
    version = parse_policy_version(policy["version"])
    expected = {"version", "transition_chi"}
    if version == 1:
        expected.add("enrollment_open")
        if type(policy.get("enrollment_open")) is not bool:
            raise ValueError("malformed account policy")
    if (
        set(policy) != expected
        or type(policy["transition_chi"]) is not int
        or not 0 < policy["transition_chi"] < 2**64
    ):
        raise ValueError("malformed account policy")
    return version


def backup_fields(value, fields):
    if type(value) is dict and "policy_version" in value:
        if type(value["policy_version"]) is not int:
            raise ValueError("invalid account backup policy version")
        parse_policy_version(value["policy_version"])
        fields = fields | {"policy_version"}
    return exact_dict(value, fields)


def _open_backup(value: dict):
    backup_fields(value, {"version", "kind", "chain_id", "sender", "record", "role", "secret"})
    if (
        type(value["version"]) is not int
        or value["version"] not in (1, 2)
        or value["kind"] != "xian-account-backup"
        or type(value["chain_id"]) is not str
        or not 1 <= len(value["chain_id"]) <= 256
        or value["role"] not in ("active", "recovery")
        or type(value["sender"]) is not str
    ):
        raise ValueError("invalid account backup")
    hex_bytes(value["sender"], 32)
    record = AccountRecord.from_dict(value["record"])
    secret = dict(exact_dict(value["secret"], {"ed25519_seed", "ml_dsa_65"}))
    backup = {**value, "record": record.to_dict(), "secret": secret}
    signer = _role_signer(backup, record)
    # Expanded keys can carry inconsistent cached material. A self-checked proof
    # exercises the private key at import, for both supported representations.
    signer(b"XIAN-BACKUP-KEY-CHECK")
    return backup, signer


def validate_backup(value: dict) -> dict:
    backup, _ = _open_backup(value)
    return backup


def encrypt_backup(value: dict, password: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(password) < 12:
        raise ValueError("use a backup password of at least 12 characters")
    clear = canonical_json(validate_backup(value)).encode()
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000, 32)
    return json.dumps(
        {
            "version": 1,
            "kind": "xian-account-backup-encrypted",
            "iterations": 600_000,
            "salt": salt.hex(),
            "iv": iv.hex(),
            "ciphertext": AESGCM(key).encrypt(iv, clear, _AAD).hex(),
        }
    )


def decrypt_backup(text: str, password: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if type(text) is not str or len(text) > 100_000:
        raise ValueError("account backup too large")
    v = exact_dict(json.loads(text), {"version", "kind", "iterations", "salt", "iv", "ciphertext"})
    if (
        type(v["version"]) is not int
        or v["version"] != 1
        or v["kind"] != "xian-account-backup-encrypted"
        or type(v["iterations"]) is not int
        or v["iterations"] != 600_000
        or type(v["ciphertext"]) is not str
        or not 32 <= len(v["ciphertext"]) <= 100_000
    ):
        raise ValueError("invalid encrypted account backup")
    salt, iv = hex_bytes(v["salt"], 16), hex_bytes(v["iv"], 12)
    ciphertext = hex_bytes(v["ciphertext"], len(v["ciphertext"]) // 2)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000, 32)
    return validate_backup(json.loads(AESGCM(key).decrypt(iv, ciphertext, _AAD)))


def _role_signer(backup, record):
    """Bind one immutable role, epoch and key pair for this opened credential."""
    keys = getattr(record, backup["role"])
    secret = backup["secret"]
    ed = SigningKey(hex_bytes(secret["ed25519_seed"], 32))
    if bytes(ed.verify_key) != keys.ed25519:
        raise ValueError("private key mismatch")
    if backup["version"] == 1:
        pq_sign = partial(backend().sign, hex_bytes(secret["ml_dsa_65"], 4032))
    else:
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

        pq = MLDSA65PrivateKey.from_seed_bytes(hex_bytes(secret["ml_dsa_65"], 32))
        if pq.public_key().public_bytes_raw() != keys.ml_dsa_65:
            raise ValueError("private key mismatch")
        pq_sign = pq.sign
    header = FRAME_TAG + record.epoch.to_bytes(8, "big")

    def sign_payload(payload, role="transaction"):
        message = signing_transcript(keys, record.epoch, payload, role=role)
        proof = header + ed.sign(message).signature + pq_sign(message)
        if not verify(keys, record.epoch, payload, proof, role=role):
            raise ValueError("signature self-check failed")
        return proof

    return sign_payload


def _proof(backup, payload, role):
    signer = _role_signer(backup, AccountRecord.from_dict(backup["record"]))
    return signer(canonical_json(payload).encode(), role).hex()


def _approval_payload(proposal_id):
    if type(proposal_id) is not str or proposal_id != proposal_id.upper():
        raise ValueError("expected a canonical wallet proposal ID")
    return b"XIAN-WALLET-APPROVAL\0v1" + hex_bytes(proposal_id.lower(), 32)


def verify_wallet_approval(record: AccountRecord, proposal_id: str, signature: str) -> bool:
    from xian_accounts.hybrid import AUTH_BYTES

    return verify(
        record.active,
        record.epoch,
        _approval_payload(proposal_id),
        hex_bytes(signature, AUTH_BYTES),
    )


class HybridWallet:
    """Spending wallet retaining the exact legacy identity; never falls back to Ed25519."""

    def __init__(self, backup: dict, *, policy_version=None):
        self._backup, self._sign_payload = _open_backup(backup)
        stored = self._backup.get("policy_version")
        self.policy_version = (
            stored if policy_version is None else parse_policy_version(policy_version)
        )
        if stored is not None and stored != self.policy_version:
            raise ValueError("account policy version does not match backup")
        if self._backup["role"] != "active":
            raise ValueError("recovery keys cannot spend")

    @property
    def public_key(self):
        return self._backup["sender"]

    @property
    def chain_id(self):
        return self._backup["chain_id"]

    @property
    def public_record(self):
        return copy.deepcopy(self._backup["record"])

    def sign_permit(
        self,
        *,
        spender: str,
        amount,
        deadline: str,
        nonce: int,
        token_contract: str = "currency",
        context: str = "",
    ) -> str:
        """Authorize a bounded allowance using only the active account credentials."""
        if not spender or not token_contract:
            raise ValueError("permit requires a token and spender")
        message = construct_permit_message(
            chain_id=self.chain_id,
            owner=self.public_key,
            token_contract=token_contract,
            spender=spender,
            value=amount,
            deadline=deadline,
            nonce=nonce,
            context=context,
        )
        payload = contract_proof_payload(token_contract, self.public_key, message)
        return self._sign_payload(payload, "contract_proof").hex()

    def sign_approval(self, proposal_id: str) -> str:
        """Approve exactly one wallet proposal digest in its own signature domain."""
        return self._sign_payload(_approval_payload(proposal_id)).hex()

    def with_committed_policy(self, policy, record=None):
        """Bind this signer to verified state. Upgrade only with an unchanged account record."""
        version = committed_policy_version(policy)
        if self.policy_version == 2 and version != 2:
            raise ValueError("cannot downgrade a strict account policy")
        if record is not None:
            if AccountRecord.from_dict(record).to_dict() != self._backup["record"]:
                raise ValueError("committed account record differs from the backup")
        elif version == 2 and self.policy_version != 2:
            raise ValueError("moving to strict policy requires the current account record")
        if self.policy_version == version:
            return self
        return HybridWallet({**self._backup, "policy_version": version})

    def export_active_backup(self, password: str) -> str:
        """Encrypt the active credential with the currently selected policy bound into it."""
        if self.policy_version is None:
            raise ValueError("select the committed policy before exporting the active backup")
        return encrypt_backup({**self._backup, "policy_version": self.policy_version}, password)

    def sign_msg(self, _message):
        raise ValueError("legacy message signing is unavailable for hybrid accounts")

    def sign_transaction(self, payload, *, vm_profile=DEFAULT_VM_PROFILE):
        if self.policy_version is None:
            raise ValueError("specify the committed account policy before offline signing")
        if vm_profile != "xian_vm_v2":
            raise ValueError("hybrid accounts require the v2 transaction wire")
        payload = validated_signing_payload(payload, self.public_key, vm_profile)
        if payload["chain_id"] != self._backup["chain_id"] or payload["contract"] == "_accounts":
            raise ValueError("account, chain or operation mismatch")
        return {
            "payload": copy.deepcopy(payload),
            "metadata": {
                "tx_format": "xian_account_v2" if self.policy_version == 2 else TX_FORMAT,
                "auth": {
                    "scheme": SCHEME,
                    "signature": self._sign_payload(canonical_json(payload).encode()).hex(),
                },
            },
        }


class AccountTransitionDraft:
    """Signing is gated by reopening BOTH encrypted new backup files."""

    def __init__(self, chain_id: str, sender: str, epoch: int):
        active, active_secret = _pair()
        recovery, recovery_secret = _pair()
        record = AccountRecord(epoch, active, recovery).to_dict()
        self.active = validate_backup(
            {
                "version": 1,
                "kind": "xian-account-backup",
                "policy_version": 1,
                "chain_id": chain_id,
                "sender": sender,
                "record": record,
                "role": "active",
                "secret": active_secret,
            }
        )
        self.recovery = validate_backup(
            {**self.active, "role": "recovery", "secret": recovery_secret}
        )
        self._verified = {}

    def export_backup(self, role: str, password: str) -> str:
        if role not in ("active", "recovery"):
            raise ValueError("invalid backup role")
        return encrypt_backup(getattr(self, role), password)

    def verify_backup(self, role: str, file_contents: str, password: str):
        if role not in ("active", "recovery"):
            raise ValueError("invalid backup role")
        self._verified.pop(role, None)
        value = decrypt_backup(file_contents, password)
        if value != getattr(self, role):
            raise ValueError("not the new backup for this account and role")
        self._verified[role] = canonical_json(value)

    @property
    def ready(self):
        return all(
            self._verified.get(role) == canonical_json(getattr(self, role))
            for role in ("active", "recovery")
        )

    def sign(self, payload: dict, authority: str | dict | None = None) -> dict:
        if not self.ready:
            raise ValueError("reopen and verify both new backups first")
        if (
            payload["sender"] != self.active["sender"]
            or payload["chain_id"] != self.active["chain_id"]
            or payload["contract"] != "_accounts"
            or payload["function"] not in ("create", "enroll", "rotate", "recover")
            or payload["kwargs"] != {"record": self.active["record"]}
        ):
            raise ValueError("transition does not match draft")
        payload = normalize_transaction_payload(payload)
        if payload["function"] == "create":
            record = AccountRecord.from_dict(self.active["record"])
            if (
                authority is not None
                or record.epoch != 0
                or account_address(record) != payload["sender"]
            ):
                raise ValueError("invalid native account address or authority")
            auth = {
                "scheme": CREATE_SCHEME,
                "signature": _proof(self.active, payload, "new_active"),
                "recovery_proof": _proof(self.recovery, payload, "new_recovery"),
            }
            return {
                "payload": copy.deepcopy(payload),
                "metadata": {"tx_format": TX_FORMAT, "auth": auth},
            }
        if payload["function"] == "enroll":
            key = SigningKey(hex_bytes(authority, 32))
            if (
                bytes(key.verify_key).hex() != payload["sender"]
                or self.active["record"]["epoch"] != 0
            ):
                raise ValueError("invalid enrollment authority")
            signature = key.sign(
                enrollment_transcript(canonical_json(payload).encode())
            ).signature.hex()
        else:
            old = validate_backup(authority)
            if (
                old["role"] != "recovery"
                or old["sender"] != payload["sender"]
                or old["chain_id"] != payload["chain_id"]
                or old["record"]["epoch"] + 1 != self.active["record"]["epoch"]
            ):
                raise ValueError("invalid transition authority")
            signature = _proof(old, payload, "authority")
        return {
            "payload": copy.deepcopy(payload),
            "metadata": {
                "tx_format": TX_FORMAT,
                "auth": {
                    "scheme": ENROLL_SCHEME if payload["function"] == "enroll" else SCHEME,
                    "signature": signature,
                    "active_proof": _proof(self.active, payload, "new_active"),
                    "recovery_proof": _proof(self.recovery, payload, "new_recovery"),
                },
            },
        }
