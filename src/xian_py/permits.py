"""Canonical fields for account-based token permits and contextual payments."""

import hashlib
from datetime import datetime, timezone

from xian_runtime_types.decimal import canonical_fixed

XIAN_PERMIT_MESSAGE_TAG = "xian-permit-v3"
_CONTRACT_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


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


def parse_contract_time(value: str) -> datetime:
    """Read canonical UTC ``YYYY-MM-DD HH:MM:SS`` text; refuse any other spelling."""
    parsed = datetime.strptime(value, _CONTRACT_TIME_FORMAT)
    if normalize_contract_time(parsed) != value:
        raise ValueError("Contract time must be UTC YYYY-MM-DD HH:MM:SS.")
    return parsed


def normalize_contract_time(value: str | datetime) -> str:
    if isinstance(value, str):
        value = parse_contract_time(value)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    # strftime pads earlier years on some platforms only.
    if value.year < 1000:
        raise ValueError("Contract time must have a four-digit year.")
    return value.strftime(_CONTRACT_TIME_FORMAT)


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
