from __future__ import annotations

import os
from pathlib import Path

from xian_py import Wallet
from xian_py.models import TransactionSubmission

DEFAULT_REGISTRY_CONTRACT = "con_registry_records"
DEFAULT_APPROVAL_CONTRACT = "con_registry_approval"


def node_url() -> str:
    return os.environ.get("XIAN_NODE_URL", "http://127.0.0.1:26657")


def chain_id() -> str | None:
    return os.environ.get("XIAN_CHAIN_ID")


def registry_contract_name() -> str:
    return os.environ.get(
        "XIAN_REGISTRY_CONTRACT",
        DEFAULT_REGISTRY_CONTRACT,
    )


def approval_contract_name() -> str:
    return os.environ.get(
        "XIAN_APPROVAL_CONTRACT",
        DEFAULT_APPROVAL_CONTRACT,
    )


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


def records_source_path() -> Path:
    env_path = os.environ.get("XIAN_REGISTRY_RECORDS_SOURCE_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()

    return Path(__file__).resolve().parent / "contracts" / "registry_records.s.py"


def approval_source_path() -> Path:
    env_path = os.environ.get("XIAN_REGISTRY_APPROVAL_SOURCE_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()

    return Path(__file__).resolve().parent / "contracts" / "registry_approval.s.py"


def projection_path() -> Path:
    env_path = os.environ.get("XIAN_REGISTRY_PROJECTION_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return Path(".registry-approval-projection.sqlite3").resolve()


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
