from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

from xian_runtime_types.decimal import canonical_fixed

from xian_py import Wallet
from xian_py.models import TransactionSubmission

DEFAULT_CONTRACT_NAME = "con_credits_ledger"


def node_url() -> str:
    return os.environ.get("XIAN_NODE_URL", "http://127.0.0.1:26657")


def chain_id() -> str | None:
    return os.environ.get("XIAN_CHAIN_ID")


def contract_name() -> str:
    return os.environ.get("XIAN_CREDITS_CONTRACT", DEFAULT_CONTRACT_NAME)


def require_wallet() -> Wallet:
    private_key = os.environ.get("XIAN_WALLET_PRIVATE_KEY")
    if not private_key:
        raise RuntimeError("XIAN_WALLET_PRIVATE_KEY is required for this example.")
    return Wallet(private_key=private_key)


def optional_wallet() -> Wallet | None:
    private_key = os.environ.get("XIAN_WALLET_PRIVATE_KEY")
    if not private_key:
        return None
    return Wallet(private_key=private_key)


def contract_source_path() -> Path:
    env_path = os.environ.get("XIAN_CREDITS_SOURCE_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()

    return Path(__file__).resolve().parent / "contracts" / "credits_ledger.s.py"


def cursor_path() -> Path:
    env_path = os.environ.get("XIAN_CREDITS_CURSOR_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return Path(".credits-ledger-cursors.json").resolve()


def projection_path() -> Path:
    env_path = os.environ.get("XIAN_CREDITS_PROJECTION_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return Path(".credits-ledger-projection.sqlite3").resolve()


def ensure_submission_succeeded(
    submission: TransactionSubmission, action: str
) -> TransactionSubmission:
    if submission.finalized and submission.receipt is not None:
        if not submission.receipt.success:
            raise RuntimeError(f"{action} failed: {submission.receipt.message}")
        return submission
    if not submission.submitted:
        raise RuntimeError(f"{action} was not submitted: {submission.message}")
    if submission.admission == "rejected":
        raise RuntimeError(f"{action} was rejected: {submission.message}")
    raise RuntimeError(f"{action} has no committed execution receipt: {submission.message}")


def parse_amount(value: object) -> int | Decimal:
    if type(value) is int:
        return value
    return Decimal(canonical_fixed(value))
