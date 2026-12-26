import asyncio
from unittest.mock import AsyncMock, patch

import pytest

import xian_py.transaction as tr
from xian_py import (
    CHI_ESTIMATE_MARGIN,
    CLAIM_UNBOND_CHI_MARGIN,
    DAO_CHI_MARGIN,
    MAX_TX_CHI,
    WITHDRAWAL_CHI_MARGIN,
    TransactionError,
    Wallet,
    XianAsync,
    chi_estimate_margin,
    chi_to_supply,
)

WITHDRAWALS = [
    ("undelegate", 20),
    ("unbond_self", 20),
    ("claim_unbond", 120),
]


def test_chi_to_supply_adds_the_fixed_margin_to_the_estimate() -> None:
    assert CHI_ESTIMATE_MARGIN == 2
    assert chi_to_supply(255) == 257
    assert chi_to_supply(0) == 2


def test_chi_to_supply_never_exceeds_the_per_transaction_cap() -> None:
    assert MAX_TX_CHI == 200_000
    assert chi_to_supply(MAX_TX_CHI - 3) == MAX_TX_CHI - 1
    assert chi_to_supply(MAX_TX_CHI - 2) == MAX_TX_CHI
    assert chi_to_supply(MAX_TX_CHI - 1) == MAX_TX_CHI
    assert chi_to_supply(MAX_TX_CHI) == MAX_TX_CHI


@pytest.mark.parametrize(("function", "margin"), WITHDRAWALS)
def test_a_validator_withdrawal_gets_its_own_margin(function, margin) -> None:
    assert (WITHDRAWAL_CHI_MARGIN, CLAIM_UNBOND_CHI_MARGIN) == (20, 120)
    assert chi_estimate_margin("validators", function) == margin
    assert chi_to_supply(4968, "validators", function) == 4968 + margin
    assert chi_to_supply(MAX_TX_CHI - margin + 1, "validators", function) == MAX_TX_CHI


@pytest.mark.parametrize(
    ("contract", "function"),
    [("con_any_dao", "vote"), ("con_any_dao", "propose"), ("con_dao_power", "unlock")],
)
def test_a_dao_call_covers_a_vote_that_turns_the_result(contract, function) -> None:
    assert DAO_CHI_MARGIN == 250
    assert chi_to_supply(1556, contract, function) == 1806


@pytest.mark.parametrize(
    ("contract", "function"),
    [
        ("validators", "delegate"),
        ("validators", "vote"),
        ("con_other", "claim_unbond"),
        ("con_other", "unlock"),
        ("currency", "transfer"),
        (None, None),
    ],
)
def test_other_calls_keep_the_small_margin(contract, function) -> None:
    assert chi_estimate_margin(contract, function) == CHI_ESTIMATE_MARGIN
    assert chi_to_supply(255, contract, function) == 257


def test_chi_to_supply_refuses_an_estimate_above_the_cap() -> None:
    with pytest.raises(TransactionError, match="200001 chi exceeds .* 200000 chi"):
        chi_to_supply(MAX_TX_CHI + 1)


def _send(
    client: XianAsync, simulation: dict, call=("currency", "transfer"), **send_options
) -> tuple:
    async def run():
        try:
            return await client.send_tx(*call, {"amount": 1}, **send_options)
        finally:
            await client.close()

    with patch.object(tr, "get_nonce_async", AsyncMock(return_value=3)) as get_nonce:
        with patch.object(tr, "simulate_tx_async", AsyncMock(return_value=simulation)) as simulate:
            with patch.object(tr, "create_tx", return_value={"signed": True}) as create_tx:
                with patch.object(
                    tr,
                    "broadcast_tx_wait_async",
                    AsyncMock(return_value={"result": {"code": 0, "hash": "abc"}}),
                ):
                    result = asyncio.run(run())
    return result, simulate, create_tx, get_nonce


def test_send_tx_supplies_the_estimate_plus_the_margin() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    result, _, create_tx, _ = _send(client, {"chi_used": 255, "status": 0})

    assert create_tx.call_args.args[0]["chi_supplied"] == 257
    assert result.chi_estimated == 255
    assert result.chi_supplied == 257


@pytest.mark.parametrize(("function", "margin"), WITHDRAWALS)
def test_send_tx_supplies_the_margin_of_a_withdrawal(function, margin) -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    result, *_ = _send(client, {"chi_used": 4968, "status": 0}, call=("validators", function))

    assert result.chi_supplied == 4968 + margin


def test_send_tx_keeps_an_explicit_chi_untouched() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    result, simulate, create_tx, _ = _send(client, {"chi_used": 255, "status": 0}, chi=255)

    simulate.assert_not_awaited()
    assert create_tx.call_args.args[0]["chi_supplied"] == 255
    assert result.chi_estimated is None
    assert result.chi_supplied == 255


def test_send_tx_refuses_an_estimate_above_the_cap_without_using_a_nonce() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())
    get_nonce = AsyncMock(return_value=3)

    async def run():
        try:
            return await client.send_tx("currency", "transfer", {"amount": 1})
        finally:
            await client.close()

    # The estimate is simulated with the nonce it will be signed with, so the
    # nonce is reserved first and released again when the send is refused.
    simulation = {"chi_used": MAX_TX_CHI + 1, "status": 0}
    with patch.object(tr, "get_nonce_async", get_nonce):
        with patch.object(tr, "simulate_tx_async", AsyncMock(return_value=simulation)):
            with pytest.raises(TransactionError, match="exceeds"):
                asyncio.run(run())

    retried, *_ = _send(client, {"chi_used": 255, "status": 0})
    assert retried.nonce == 3
