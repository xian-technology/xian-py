import asyncio
import json
from base64 import b64encode
from decimal import Decimal, localcontext
from unittest.mock import AsyncMock, patch

import pytest

import xian_py.transaction as tr
from xian_py import AbciError, TransactionError, Xian, XianAsync, chi_to_supply
from xian_py.fees import execution_fee, fee_policy_from_simulation, fee_reservation

PAID = {"tx_fee_mode": "paid_metered", "chi_rate": 3, "max_tx_chi": 300}
FREE = dict(PAID, tx_fee_mode="free_metered")
QUOTE = dict(PAID, chi_used=2, chi_rate="3", estimated_fee="0." + "6" * 30)
RECORD = {"tx_fee_mode": "free_metered", "max_tx_chi": 300, "max_block_chi": 1000}


def test_fee_matches_settlement_and_reservation_covers_exact_admission():
    with localcontext() as context:
        context.prec = 5
        assert fee_policy_from_simulation(QUOTE) == PAID
        assert execution_fee(2, PAID) == Decimal(QUOTE["estimated_fee"])
        assert fee_reservation(2, PAID) == Decimal("0." + "6" * 29 + "7")
        assert fee_reservation(300, PAID) == execution_fee(300, PAID) == 100
        assert execution_fee(2, FREE) == fee_reservation(300, FREE) == 0
        assert execution_fee(0, PAID) == fee_reservation(0, PAID) == 0
        assert (
            fee_policy_from_simulation(dict(QUOTE, tx_fee_mode="free_metered", estimated_fee="0"))
            == FREE
        )


def test_a_zero_amount_cannot_prove_free_mode():
    assert fee_policy_from_simulation({"chi_used": 0}) is None
    assert fee_policy_from_simulation(None) is None
    rate = 10**61 - 1
    policy = fee_policy_from_simulation(dict(QUOTE, chi_rate=str(rate), estimated_fee="0"))
    assert policy == dict(PAID, chi_rate=rate)
    assert execution_fee(2, policy) == 0
    assert fee_reservation(2, policy) == Decimal("1e-30")


@pytest.mark.parametrize("chi", [-1, True, 1.0, "1", 301])
def test_bad_budgets_are_rejected_even_in_free_mode(chi):
    with pytest.raises(TransactionError):
        fee_reservation(chi, FREE)


@pytest.mark.parametrize(
    "changes",
    [
        {"tx_fee_mode": None},
        {"tx_fee_mode": "free_metered"},
        {"tx_fee_mode": "free"},
        {"estimated_fee": "0"},
        {"estimated_fee": 0},
        {"estimated_fee": "0.66"},
        {"chi_rate": 3},
        {"chi_rate": "03"},
        {"chi_rate": "0"},
        {"chi_rate": str(10**61)},
        {"max_tx_chi": 0},
        {"max_tx_chi": True},
        {"max_tx_chi": 1_000_001},
    ],
)
def test_reject_incomplete_or_inconsistent_fee_fields(changes):
    with pytest.raises(AbciError):
        fee_policy_from_simulation(QUOTE | changes)


def test_current_caps_bound_margins_above_and_below_the_legacy_default():
    assert chi_to_supply(290, "validators", "vote", max_tx_chi=300) == 300
    assert chi_to_supply(200_001, max_tx_chi=500_000) == 200_003
    with pytest.raises(TransactionError):
        chi_to_supply(301, max_tx_chi=300)


def reply(key, info, text, height=7):
    response = {
        "key": b64encode(key.encode()).decode(),
        "value": b64encode(text.encode()).decode(),
        "info": info,
        "height": str(height),
        "code": 0,
    }
    return {"result": {"response": response}}


def state(record=RECORD, rate="3", height=7):
    return [
        reply("__fee_policy", "dict", json.dumps(record)),
        reply("chi_cost.S:value", "int", rate, height),
    ]


def test_sync_fallback_retries_across_commits_then_returns_exact_policy():
    reads = AsyncMock(side_effect=state(height=8) + state())
    with (
        patch.object(tr, "abci_query_async", reads),
        Xian("http://node", chain_id="test") as client,
    ):
        assert client.get_fee_policy() == FREE
    assert [call.args[1] for call in reads.await_args_list] == [
        "/get/__fee_policy",
        "/get/chi_cost.S:value",
    ] * 2


@pytest.mark.parametrize(
    "responses",
    [
        state(None),
        state([":::"]),
        [
            reply("__fee_policy", "dict", '{"tx_fee_mode":0,"max_tx_chi":1,"max_block_chi":1}'),
            state()[1],
        ],
        [reply("__fee_policy", "dict", '{"a":1,"b":2,"c":}'), state()[1]],
        [
            reply("__fee_policy", "dict", json.dumps(RECORD)[:-1] + ', "max_tx_chi": 300}'),
            state()[1],
        ],
        state(dict(RECORD, max_block_chi=299)),
        state(dict(RECORD, extra=True)),
        state(rate="3_0"),
        state(rate=""),
        state(rate="0"),
        state(rate="3.0"),
        state(height=8) * 2,
        state(height=0),
        [state()[0], reply("other", "int", "3")],
        [state()[0], reply("chi_cost.S:value", "str", "3")],
    ],
)
def test_async_fallback_fails_closed_on_missing_or_malformed_policy(responses):
    async def read():
        async with XianAsync("http://node", chain_id="test") as client:
            return await client.get_fee_policy()

    with (
        patch.object(tr, "abci_query_async", AsyncMock(side_effect=responses)),
        pytest.raises(AbciError),
    ):
        asyncio.run(read())


def test_public_sdk_fee_helpers_validate_mutable_terms_and_wire_types():
    import xian_py

    assert xian_py.fee_policy_from_simulation(QUOTE) == PAID
    assert xian_py.execution_fee(3, PAID) == 1
    assert xian_py.fee_reservation(3, PAID) == 1
    for rate in (None, True, 0, 10**61):
        with pytest.raises(AbciError):
            execution_fee(0, dict(FREE, chi_rate=rate))
    with pytest.raises(AbciError):
        fee_policy_from_simulation([])
    with pytest.raises(AbciError):
        fee_policy_from_simulation({"estimated_fee": "0"})
    with pytest.raises(AbciError):
        fee_policy_from_simulation(dict(QUOTE, chi_used=1))
    with pytest.raises(TransactionError):
        fee_policy_from_simulation(dict(QUOTE, chi_used=301))


@pytest.mark.parametrize("value", [-1, True, 1.5, "1"])
def test_chi_margins_only_apply_to_nonnegative_integer_estimates(value):
    with pytest.raises(TransactionError):
        chi_to_supply(value)
    with pytest.raises(TransactionError):
        chi_to_supply(3, max_tx_chi=value)


@pytest.mark.parametrize(("cap", "block"), [(1, 1), (1_000_000, 10_000_000)])
def test_cap_and_rate_boundaries_include_the_endpoints(cap, block):
    records = state(dict(RECORD, max_tx_chi=cap, max_block_chi=block), rate="1")
    with (
        patch.object(tr, "abci_query_async", AsyncMock(side_effect=records)),
        Xian("http://node", chain_id="test") as client,
    ):
        policy = client.get_fee_policy()
        assert policy == dict(FREE, chi_rate=1, max_tx_chi=cap)
        assert chi_to_supply(cap, max_tx_chi=cap) == cap


@pytest.mark.parametrize("bad_value", [None, "Mw==!", "!!Mw=="])
def test_malformed_rate_bytes_do_not_become_a_valid_price(bad_value):
    records = state()
    records[1]["result"]["response"]["value"] = bad_value
    with (
        patch.object(tr, "abci_query_async", AsyncMock(side_effect=records)),
        Xian("http://node", chain_id="test") as client,
        pytest.raises(AbciError),
    ):
        client.get_fee_policy()


@pytest.mark.parametrize("invalid", [0, 1_000_001])
def test_invalid_chain_caps_are_rejected_even_for_zero_estimates(invalid):
    with pytest.raises(TransactionError):
        chi_to_supply(0, max_tx_chi=invalid)
