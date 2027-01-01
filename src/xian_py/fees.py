"""Public transaction fees in XIAN, at the VM's 30-place settlement precision."""

from __future__ import annotations

import re
from base64 import b64decode, b64encode
from collections.abc import Mapping
from decimal import Decimal
from typing import Literal, TypedDict

from xian_runtime_types.decimal import canonical_fixed
from xian_runtime_types.encoding import loads_wire_json

from xian_py.exception import AbciError, TransactionError

VM_MAX_TX_CHI = 1_000_000
_SCALE = 10**30
_FEE_FIELDS = {"tx_fee_mode", "chi_rate", "max_tx_chi", "estimated_fee"}


class FeePolicy(TypedDict):
    tx_fee_mode: Literal["paid_metered", "free_metered"]
    chi_rate: int
    max_tx_chi: int


def _policy(mode, rate, cap) -> FeePolicy:
    if mode not in ("paid_metered", "free_metered"):
        raise AbciError("Invalid transaction fee mode")
    if type(rate) is not int or not 0 < rate < 10**61:
        raise AbciError("Invalid chi rate")
    if type(cap) is not int or not 0 < cap <= VM_MAX_TX_CHI:
        raise AbciError("Invalid transaction chi limit")
    return {"tx_fee_mode": mode, "chi_rate": rate, "max_tx_chi": cap}


def _rate(text) -> int:
    if not isinstance(text, str) or not re.fullmatch(r"[1-9][0-9]{0,60}", text):
        raise AbciError("Invalid chi rate")
    return int(text)


def _amount(chi: int, policy: FeePolicy, *, reserve: bool) -> Decimal:
    # A caller may have changed a policy dict since it was read.
    terms = _policy(policy.get("tx_fee_mode"), policy.get("chi_rate"), policy.get("max_tx_chi"))
    if type(chi) is not int or not 0 <= chi <= terms["max_tx_chi"]:
        raise TransactionError("Chi outside the network limit")
    if terms["tx_fee_mode"] == "free_metered":
        return Decimal(0)
    # Admission compares balance * rate with the entire supply before truncation.
    # Integer arithmetic avoids the caller's Decimal precision and rounding mode.
    units, remainder = divmod(chi * _SCALE, terms["chi_rate"])
    if reserve and remainder:
        units += 1
    return Decimal(canonical_fixed(Decimal(f"{units}e-30")))


def execution_fee(chi: int, policy: FeePolicy) -> Decimal:
    """Price the consumed chi in XIAN, truncated as in VM settlement."""
    return _amount(chi, policy, reserve=False)


def fee_reservation(chi: int, policy: FeePolicy) -> Decimal:
    """Minimum XIAN balance for the whole chi budget, including any margin."""
    return _amount(chi, policy, reserve=True)


def fee_policy_from_simulation(simulation: Mapping | None) -> FeePolicy | None:
    """Return None for a skipped or older quote. Reject partial or inconsistent quotes."""
    if simulation is None:
        return None
    if not isinstance(simulation, Mapping):
        raise AbciError("Invalid simulation fee response")
    if _FEE_FIELDS.isdisjoint(simulation):
        return None
    policy = _policy(
        simulation.get("tx_fee_mode"),
        _rate(simulation.get("chi_rate")),
        simulation.get("max_tx_chi"),
    )
    expected = execution_fee(simulation.get("chi_used"), policy)
    if simulation.get("estimated_fee") != canonical_fixed(expected):
        raise AbciError("Inconsistent simulation fee")
    return policy


def _committed_text(response: dict, key: str, info: str) -> tuple[str, str]:
    height = str(response.get("height"))
    if (
        response.get("key") != b64encode(key.encode()).decode()
        or response.get("info") != info
        or not re.fullmatch(r"[1-9][0-9]*", height)
        or not isinstance(response.get("value"), str)
    ):
        raise AbciError("Invalid committed fee data")
    return height, b64decode(response["value"], validate=True).decode()


def committed_fee_policy(policy: dict, rate: dict) -> FeePolicy | None:
    """Return None only if the two state queries straddled a commit."""
    try:
        height, text = _committed_text(policy, "__fee_policy", "dict")
        other, price = _committed_text(rate, "chi_cost.S:value", "int")
        # A flat policy has exactly three scalar fields. Refuse duplicate keys.
        if text.count(":") != 3:
            raise AbciError("Invalid committed fee policy")
        state = loads_wire_json(text)
    except (ValueError, RecursionError) as exc:
        raise AbciError("Invalid committed fee policy", cause=exc) from exc
    if not isinstance(state, dict):
        raise AbciError("Invalid committed fee policy")
    terms = _policy(state.get("tx_fee_mode"), _rate(price), state.get("max_tx_chi"))
    block = state.get("max_block_chi")
    if type(block) is not int or not terms["max_tx_chi"] <= block <= 10_000_000:
        raise AbciError("Invalid block chi limit")
    return terms if height == other else None
