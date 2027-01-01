"""The chi a transaction supplies when the caller does not choose it."""

from __future__ import annotations

from xian_py.exception import TransactionError
from xian_py.fees import VM_MAX_TX_CHI

# Chi added to the simulated estimate. A simulation is exact for the state it
# ran on, but a transaction that lands between simulation and execution can
# change that state: a stored value can grow by a byte, so execution can need
# one chi more than the estimate and would fail with "Out of chi". A paid
# transaction pays half of the chi it leaves unused (rounded down), so the
# margin costs the sender at most one chi.
CHI_ESTIMATE_MARGIN = 2

# Chi added for the calls that change a validator's withdrawal queue, which is
# sorted by unlock time. Measured on 24 December 2026 with withdrawal periods of
# 1 to 14 days: a new withdrawal waits at the end of the queue and needs at most
# 12 chi more when others land first. A claim takes an entry out, which moves
# another one: about 58 chi per level, almost always below 120.
WITHDRAWAL_CHI_MARGIN = 20
CLAIM_UNBOND_CHI_MARGIN = 120

# Chi added for the calls of a DAO. Measured on 26 December 2026: a vote that
# turns the result needs 170 chi more than one that does not, and the first
# call in a block that asks for the block's time 60 more than the next one.
DAO_CHI_MARGIN = 250

# Chi added for a vote of the validators. The vote that decides also carries out
# the proposal, but it is often simulated while an earlier vote is still missing.
# Measured on 27 December 2026: a change of the validator policy (1,550) and the
# removal of a member (1,300) need the most with five validators, and this covers
# every proposal with up to 13. With more, or with `hybrid` selection, a deciding
# vote can still run out of chi, then vote again. A vote that does not decide pays
# half of the margin.
VALIDATOR_VOTE_CHI_MARGIN = 1_900

# Chi added for a cancelled treasury payout. Measured on 27 December 2026: the
# cancellation that stops the payout needs up to 29 chi more than one before it,
# and two validators often cancel at the same moment.
CANCEL_PAYOUT_CHI_MARGIN = 40

_CALL_MARGINS = {
    ("validators", "undelegate"): WITHDRAWAL_CHI_MARGIN,
    ("validators", "unbond_self"): WITHDRAWAL_CHI_MARGIN,
    ("validators", "claim_unbond"): CLAIM_UNBOND_CHI_MARGIN,
    ("con_dao_power", "unlock"): DAO_CHI_MARGIN,
    ("validators", "vote"): VALIDATOR_VOTE_CHI_MARGIN,
    ("governance", "vote"): VALIDATOR_VOTE_CHI_MARGIN,
    ("dao", "cancel_payout"): CANCEL_PAYOUT_CHI_MARGIN,
}
# Every DAO is a contract of its own, so these are known by their function.
_DAO_FUNCTIONS = frozenset({"propose", "vote"})

# Default per-transaction cap for older simulations without a fee quote.
# CheckTx refuses a transaction that supplies more.
MAX_TX_CHI = 200_000


def chi_estimate_margin(contract: str | None = None, function: str | None = None) -> int:
    """The chi to add to the estimate of a call to ``contract.function``."""
    if function in _DAO_FUNCTIONS and (contract or "").startswith("con_"):
        return DAO_CHI_MARGIN
    return _CALL_MARGINS.get((contract, function), CHI_ESTIMATE_MARGIN)


def chi_to_supply(
    estimated: int,
    contract: str | None = None,
    function: str | None = None,
    *,
    max_tx_chi: int = MAX_TX_CHI,
) -> int:
    """The chi to supply for a call whose simulation used ``estimated`` chi.

    Name the call: some calls need a larger margin (``chi_estimate_margin``)."""
    if type(max_tx_chi) is not int or not 0 < max_tx_chi <= VM_MAX_TX_CHI:
        raise TransactionError("Invalid transaction chi limit")
    if type(estimated) is not int or estimated < 0:
        raise TransactionError("Invalid chi estimate")
    if estimated > max_tx_chi:
        raise TransactionError(
            f"the simulated cost of {estimated} chi exceeds the per-transaction "
            f"limit of {max_tx_chi} chi"
        )
    return min(estimated + chi_estimate_margin(contract, function), max_tx_chi)
