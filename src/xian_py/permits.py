"""Canonical fields for account-based token permits and contextual payments."""

import hashlib
from datetime import datetime, timezone

from xian_accounts.hybrid import hex_bytes
from xian_runtime_types.decimal import canonical_fixed

XIAN_PERMIT_MESSAGE_TAG = "xian-permit-v3"


def _canonical_decimal_text(value: object, *, allow_zero: bool) -> str:
    text = canonical_fixed(value)
    if text.startswith("-") or (text == "0" and not allow_zero):
        raise ValueError(
            "Amount must be non-negative." if allow_zero else "Amount must be positive."
        )
    return text


def canonical_amount(value: object) -> str:
    return _canonical_decimal_text(value, allow_zero=False)


def canonical_permit_amount(value: object) -> str:
    return _canonical_decimal_text(value, allow_zero=True)


def normalize_contract_time(value: str | datetime) -> str:
    if isinstance(value, str):
        value = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.strftime("%Y-%m-%d %H:%M:%S")


def field_digest(value: str) -> str:
    return hashlib.sha3_256(("s:" + value).encode("utf-8")).hexdigest()


def construct_permit_message(
    *,
    token_contract: str,
    owner: str,
    spender: str,
    value: object,
    deadline: str,
    chain_id: str,
    nonce: int,
    context: str = "",
) -> str:
    if type(nonce) is not int or nonce < 0:
        raise ValueError("nonce must be a non-negative integer.")
    fields = (
        chain_id,
        token_contract,
        owner,
        spender,
        canonical_permit_amount(value),
        normalize_contract_time(deadline),
        str(nonce),
        context,
    )
    return XIAN_PERMIT_MESSAGE_TAG + ":" + ":".join(field_digest(field) for field in fields)


def contract_proof_payload(owner: str, message: str) -> bytes:
    return b"XIAN-CONTRACT-PROOF\0\x01" + hex_bytes(owner, 32) + message.encode("utf-8")
