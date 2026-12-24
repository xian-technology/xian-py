"""The chi a transaction supplies when the caller does not choose it."""

from __future__ import annotations

from xian_py.exception import TransactionError

# Chi added to the simulated estimate. A simulation is exact for the state it
# ran on, but a transaction that lands between simulation and execution can
# change that state: a stored value can grow by a byte, so execution can need
# one chi more than the estimate and would fail with "Out of chi". A paid
# transaction pays half of the chi it leaves unused (rounded down), so the
# margin costs the sender at most one chi.
CHI_ESTIMATE_MARGIN = 2

# Chi added for the calls that change a validator's withdrawal queue. The queue
# is sorted by unlock time, so other withdrawals that land first can move the
# entry: each level it moves costs about 58 chi. Measured on 24 December 2026:
# starting a withdrawal needs at most 116 more, claiming one rarely up to 225.
WITHDRAWAL_CHI_MARGIN = 120
_WITHDRAWAL_CALLS = {
    ("validators", "undelegate"),
    ("validators", "unbond_self"),
    ("validators", "claim_unbond"),
}

# The chain's per-transaction chi cap (genesis fee policy ``max_tx_chi``).
# CheckTx refuses a transaction that supplies more.
MAX_TX_CHI = 200_000


def chi_estimate_margin(contract: str | None = None, function: str | None = None) -> int:
    """The chi to add to the estimate of a call to ``contract.function``."""
    if (contract, function) in _WITHDRAWAL_CALLS:
        return WITHDRAWAL_CHI_MARGIN
    return CHI_ESTIMATE_MARGIN


def chi_to_supply(estimated: int, contract: str | None = None, function: str | None = None) -> int:
    """The chi to supply for a call whose simulation used ``estimated`` chi.

    Name the call: some calls need a larger margin (``chi_estimate_margin``)."""
    if estimated > MAX_TX_CHI:
        raise TransactionError(
            f"the simulated cost of {estimated} chi exceeds the per-transaction "
            f"limit of {MAX_TX_CHI} chi"
        )
    return min(estimated + chi_estimate_margin(contract, function), MAX_TX_CHI)
