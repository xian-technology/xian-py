import asyncio
import base64
import hashlib
import inspect
import json
from datetime import datetime, timezone
from sys import float_info
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import aiohttp
import pytest
from _http_fakes import FakeJsonBody
from xian_runtime_types.decimal import ContractingDecimal

import xian_py.transaction as tr
from xian_py.config import (
    MAX_RESPONSE_BYTES,
    RetryEvent,
    RetryPolicy,
    SubmissionConfig,
    TransportConfig,
    WatcherConfig,
    XianClientConfig,
)
from xian_py.exception import (
    AbciError,
    ResponseTooLargeError,
    RpcError,
    SimulationError,
    TokenNotFoundError,
    TransportError,
    TxTimeoutError,
    XianException,
)
from xian_py.models import (
    BdsStatus,
    DeveloperRewardSummary,
    DexCandle,
    IndexedBlock,
    IndexedEvent,
    IndexedTransaction,
    LiveEvent,
    NodeStatus,
    PerformanceStatus,
    TokenBalance,
    TokenBalancePage,
    TokenContract,
    TokenContractPage,
    TransactionReceipt,
    TransactionSubmission,
)
from xian_py.projectors import EventProjector, EventSource
from xian_py.wallet import Wallet
from xian_py.xian import Xian
from xian_py.xian_async import XianAsync

COMPLEX_LEDGER_SOURCE = """
LedgerEvent = LogEvent(
    "LedgerTransfer",
    {
        "sender": indexed(str),
        "recipient": indexed(str),
        "amount": int,
    },
)

owner = Variable()
total_supply = Variable()
balances = Hash(default_value=0)
allowances = Hash(default_value=0)
audit_log = Hash()
audit_count = Variable()


def require_positive(amount: int):
    assert isinstance(amount, int), "amount must be an integer!"
    assert amount > 0, "amount must be positive!"


def record(action: str, account: str, amount: int):
    index = audit_count.get()
    audit_log[index, "action"] = action
    audit_log[index, "account"] = account
    audit_log[index, "amount"] = amount
    audit_count.set(index + 1)


@construct
def seed(initial_owner: str = None, supply: int = 1):
    if initial_owner is None or initial_owner == "":
        initial_owner = ctx.caller
    require_positive(supply)
    owner.set(initial_owner)
    total_supply.set(supply)
    balances[initial_owner] = supply
    audit_count.set(0)
    record("seed", initial_owner, supply)


@export
def transfer(amount: int, to: str):
    require_positive(amount)
    sender = ctx.caller
    assert isinstance(to, str) and to != "", "recipient required!"
    assert balances[sender] >= amount, "insufficient balance!"
    balances[sender] -= amount
    balances[to] += amount
    record("transfer", sender, amount)
    LedgerEvent({"sender": sender, "recipient": to, "amount": amount})
    return balances[sender]


@export
def approve(amount: int, spender: str):
    require_positive(amount)
    assert isinstance(spender, str) and spender != "", "spender required!"
    allowances[ctx.caller, spender] = amount
    record("approve", spender, amount)
    return allowances[ctx.caller, spender]


@export
def transfer_from(amount: int, owner_account: str, to: str):
    require_positive(amount)
    spender = ctx.caller
    assert allowances[owner_account, spender] >= amount, "allowance too low!"
    assert balances[owner_account] >= amount, "insufficient balance!"
    allowances[owner_account, spender] -= amount
    balances[owner_account] -= amount
    balances[to] += amount
    record("transfer_from", owner_account, amount)
    LedgerEvent({"sender": owner_account, "recipient": to, "amount": amount})
    return allowances[owner_account, spender]


@export
def batch_transfer(recipients: list[str], amounts: list[int]):
    assert len(recipients) == len(amounts), "batch length mismatch!"
    sent = 0
    i = 0
    while i < len(recipients):
        transfer(amounts[i], recipients[i])
        sent += amounts[i]
        i += 1
    return sent


@export
def snapshot(accounts: list[str]) -> dict:
    result = {}
    for account in accounts:
        result[account] = balances[account]
    return result
"""


def _b64(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("utf-8")


def _ws_tx_payload(
    execution: dict,
    *,
    height: str = "12",
    index: int = 0,
    tx_hash: str | None = None,
) -> dict:
    resolved_tx_hash = tx_hash or execution.get("hash")
    result: dict[str, object] = {
        "query": "xian.event='Tx'",
        "data": {
            "type": "xian/event/Tx",
            "value": {
                "TxResult": {
                    "height": height,
                    "index": index,
                    "result": {
                        "data": _b64(json.dumps(execution)),
                        "events": [],
                    },
                }
            },
        },
    }
    if resolved_tx_hash is not None:
        result["events"] = {
            "tx.hash": [resolved_tx_hash],
            "tx.height": [height],
        }
    return {
        "jsonrpc": "2.0",
        "result": result,
    }


def _graphql_event_node(
    event_id: int,
    *,
    tx_hash: str,
    contract: str = "currency",
    event: str = "Transfer",
    signer: str = "alice",
    caller: str = "alice",
    data_indexed: dict | None = None,
    data: dict | None = None,
    block_height: int = 12,
    event_index: int = 0,
    created: str = "2026-03-23T12:00:12Z",
) -> dict:
    return {
        "id": event_id,
        "txHash": tx_hash,
        "contract": contract,
        "event": event,
        "signer": signer,
        "caller": caller,
        "dataIndexed": data_indexed or {},
        "data": data or {},
        "created": created,
        "blockHeight": str(block_height),
        "txIndex": 3,
        "eventIndex": event_index,
    }


class _FakeResponse(FakeJsonBody):
    def __init__(self, payload: dict):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self) -> None:
        return None


class _FakeSession:
    def __init__(
        self,
        *,
        get_responses: list[_FakeResponse] | None = None,
        post_responses: list[_FakeResponse] | None = None,
    ):
        self.get_responses = list(get_responses or [])
        self.post_responses = list(post_responses or [])
        self.post_calls: list[tuple[str, dict]] = []
        self.closed = False

    def get(self, url: str, **kwargs) -> _FakeResponse:
        return self.get_responses.pop(0)

    def post(self, url: str, **kwargs) -> _FakeResponse:
        self.post_calls.append((url, kwargs))
        return self.post_responses.pop(0)

    async def close(self) -> None:
        self.closed = True


class _FakeWebSocket:
    def __init__(self, payloads: list[dict]):
        self.payloads = list(payloads)
        self.sent: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    async def receive(self):
        if not self.payloads:
            return SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=None)
        return SimpleNamespace(
            type=aiohttp.WSMsgType.TEXT,
            data=json.dumps(self.payloads.pop(0)),
        )

    def exception(self):
        return None


class _FakeWebSocketSession:
    def __init__(self, *, websocket=None, connect_error: Exception | None = None):
        self.websocket = websocket
        self.connect_error = connect_error
        self.ws_connect_calls: list[tuple[str, dict]] = []
        self.closed = False

    def ws_connect(self, url: str, **kwargs):
        self.ws_connect_calls.append((url, kwargs))
        if self.connect_error is not None:
            raise self.connect_error
        return self.websocket

    async def close(self) -> None:
        self.closed = True


class _InvalidWallet:
    public_key = "not-an-ed25519-key"

    def sign_msg(self, msg: str) -> str:
        return "sig"


def test_xian_async_send_tx_populates_chain_id_nonce_and_chi() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", wallet=wallet)
    client.get_chain_id = AsyncMock(return_value="xian-mainnet-1")

    async def run_send_tx() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
            )
        finally:
            await client.close()

    with patch.object(tr, "get_nonce_async", AsyncMock(return_value=11)) as get_nonce_async:
        with patch.object(
            tr,
            "simulate_tx_async",
            AsyncMock(return_value={"chi_used": 77}),
        ) as simulate_tx_async:
            with patch.object(
                tr,
                "create_tx",
                return_value={"signed": True},
            ) as create_tx:
                with patch.object(
                    tr,
                    "broadcast_tx_wait_async",
                    AsyncMock(return_value={"result": {"code": 0, "hash": "abc123"}}),
                ) as broadcast_tx_wait_async:
                    result = asyncio.run(run_send_tx())

    get_nonce_async.assert_awaited_once_with(
        "http://node",
        wallet.public_key,
        session=ANY,
        max_response_bytes=MAX_RESPONSE_BYTES,
    )
    simulate_tx_async.assert_awaited_once()
    create_payload = create_tx.call_args.args[0]
    assert create_payload["chain_id"] == "xian-mainnet-1"
    assert create_payload["nonce"] == 11
    assert create_payload["chi_supplied"] == 79
    broadcast_tx_wait_async.assert_awaited_once()
    broadcast_args = broadcast_tx_wait_async.await_args
    assert broadcast_args.args[0] == "http://node"
    assert isinstance(broadcast_args.args[1], tr.PreparedTransaction)
    assert broadcast_args.args[1].json_bytes == tr.canonical_json({"signed": True}).encode("utf-8")
    assert broadcast_args.kwargs["session"] is not None
    assert result.submitted is True
    assert result.admission == "accepted"
    assert result.finalized is False
    assert result.tx_hash == "abc123"
    assert result.chi_estimated == 77
    assert result.chi_supplied == 79


def _send_with_node(client, simulation, *, nonce=None, network_nonce=10):
    """Run an automatic-chi transfer against a mocked node; return the mocks."""

    async def run() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency", "transfer", {"amount": 1, "to": "bob"}, nonce=nonce
            )
        finally:
            await client.close()

    simulate = AsyncMock(return_value=simulation)
    broadcast = AsyncMock(return_value={"result": {"code": 0, "hash": "abc123"}})
    with (
        patch.object(tr, "get_nonce_async", AsyncMock(return_value=network_nonce)),
        patch.object(tr, "simulate_tx_async", simulate),
        patch.object(tr, "broadcast_tx_wait_async", broadcast),
    ):
        outcome = asyncio.run(run())
    return outcome, simulate, broadcast


def test_automatic_chi_stops_at_the_governed_cap():
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())
    simulation = {
        "status": 0,
        "chi_used": 299,
        "result": None,
        "tx_fee_mode": "paid_metered",
        "max_tx_chi": 300,
        "chi_rate": "100",
        "estimated_fee": "2.99",
    }
    outcome, _, _ = _send_with_node(client, simulation)
    assert outcome.chi_supplied == 300


@pytest.mark.parametrize("explicit_nonce", [None, 100])
def test_automatic_chi_is_simulated_with_the_nonce_the_transaction_is_signed_with(
    explicit_nonce,
) -> None:
    # The node sizes the estimated envelope with the payload's nonce, else its
    # committed next nonce, which ignores this sender's pending transactions:
    # 9 committed and 10 pending makes the signed envelope a byte longer.
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())
    simulation = {"status": 0, "chi_used": 77, "result": None}

    outcome, simulate, _ = _send_with_node(client, simulation, nonce=explicit_nonce)

    signed_nonce = 10 if explicit_nonce is None else explicit_nonce
    assert outcome.nonce == signed_nonce
    assert simulate.await_args.args[1]["nonce"] == signed_nonce


@pytest.mark.parametrize(
    ("chi_used", "result"),
    [
        (23, "AssertionError: Not enough coins to send!"),
        (200_000, "Out of chi."),
        (0, "Simulation capacity exceeded on this node; retry later"),
    ],
)
def test_automatic_chi_refuses_a_call_whose_simulation_failed(chi_used, result) -> None:
    # A failed dry run describes a transaction that fails on chain and pays
    # its fee (or one CheckTx rejects for supplying 0 chi).
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())
    simulation = {"status": 1, "chi_used": chi_used, "result": result, "state": []}

    with pytest.raises(SimulationError, match=result.split(" ")[0]):
        _send_with_node(client, simulation)

    nonce_after, _, broadcast = _send_with_node(
        client, {"status": 0, "chi_used": 77, "result": None}
    )
    assert nonce_after.nonce == 10
    broadcast.assert_awaited_once()


def test_xian_async_estimate_chi_reports_the_simulated_chi_to_supply() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    async def run_estimate() -> dict[str, object]:
        try:
            return await client.estimate_chi(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
            )
        finally:
            await client.close()

    with patch.object(
        tr,
        "simulate_tx_async",
        AsyncMock(return_value={"chi_used": 77, "status": 0}),
    ) as simulate_tx_async:
        estimate = asyncio.run(run_estimate())

    simulate_tx_async.assert_awaited_once()
    assert estimate == {"estimated": 77, "simulation": {"chi_used": 77, "status": 0}}


def test_xian_async_submit_contract_forwards_source_code() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    sentinel = object()

    async def run_submit():
        try:
            return await client.submit_contract(
                "con_probe",
                "@export\ndef ping():\n    return 'pong'\n",
                args={"value": 7},
                nonce=42,
            )
        finally:
            await client.close()

    with patch.object(
        client,
        "send_tx",
        AsyncMock(return_value=sentinel),
    ) as send_tx:
        result = asyncio.run(run_submit())

    assert result is sentinel
    assert send_tx.await_args.args == (
        "submission",
        "submit_contract",
        {
            "name": "con_probe",
            "constructor_args": {"value": 7},
            "code": "@export\ndef ping():\n    return 'pong'\n",
        },
    )
    assert send_tx.await_args.kwargs["nonce"] == 42


def test_xian_async_submit_contract_rejects_missing_source_code() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    async def run_submit():
        try:
            return await client.submit_contract(
                "con_probe",
                "",
            )
        finally:
            await client.close()

    with pytest.raises(
        TypeError,
        match="code must be a non-empty string",
    ):
        asyncio.run(run_submit())


def test_xian_async_submit_contract_estimates_chi_from_source_payload() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    source = "@export\ndef ping():\n    return 'pong'\n"

    async def run_submit() -> TransactionSubmission:
        try:
            return await client.submit_contract(
                "con_probe",
                source,
                args={"value": 7},
            )
        finally:
            await client.close()

    with patch.object(tr, "get_nonce_async", AsyncMock(return_value=11)):
        with patch.object(
            tr,
            "simulate_tx_async",
            AsyncMock(return_value={"chi_used": 90}),
        ) as simulate_tx_async:
            with patch.object(
                tr,
                "create_tx",
                MagicMock(return_value={"signed": True}),
            ) as create_tx:
                with patch.object(
                    tr,
                    "broadcast_tx_wait_async",
                    AsyncMock(return_value={"result": {"code": 0, "hash": "abc123"}}),
                ):
                    result = asyncio.run(run_submit())

    simulate_tx_async.assert_awaited_once()
    simulated_payload = simulate_tx_async.await_args.args[1]
    assert simulated_payload["contract"] == "submission"
    assert simulated_payload["function"] == "submit_contract"
    assert simulated_payload["kwargs"] == {
        "name": "con_probe",
        "constructor_args": {"value": 7},
        "code": source,
    }
    assert "deployment_artifacts" not in simulated_payload["kwargs"]

    signed_payload = create_tx.call_args.args[0]
    assert signed_payload["chi_supplied"] == 92
    assert result.chi_estimated == 90
    assert result.chi_supplied == 92


def test_xian_submit_contract_forwards_source_code() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-local-1", wallet=wallet)
    sentinel = object()

    try:
        with patch.object(
            client._async_client,
            "submit_contract",
            AsyncMock(return_value=sentinel),
        ) as submit_contract:
            result = client.submit_contract(
                "con_probe",
                "@export\ndef ping():\n    return 'pong'\n",
                args={"value": 7},
            )
    finally:
        client.close()

    assert result is sentinel
    assert submit_contract.await_args.args == (
        "con_probe",
        "@export\ndef ping():\n    return 'pong'\n",
    )
    assert submit_contract.await_args.kwargs == {"args": {"value": 7}}


def test_xian_async_deploy_contract_submits_source_code() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    sentinel = object()

    async def run_deploy():
        try:
            return await client.deploy_contract(
                "con_probe",
                "value = Variable()\n",
                args={"value": 7},
            )
        finally:
            await client.close()

    with patch.object(
        client,
        "submit_contract",
        AsyncMock(return_value=sentinel),
    ) as submit_contract:
        result = asyncio.run(run_deploy())

    assert result is sentinel
    submit_contract.assert_awaited_once_with(
        "con_probe",
        "value = Variable()\n",
        args={"value": 7},
        chi=None,
        nonce=None,
        mode=None,
        wait_for_tx=None,
        timeout_seconds=None,
        poll_interval_seconds=None,
    )


def test_xian_async_deploy_contract_does_not_require_local_compiler() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    sentinel = object()

    async def run_deploy():
        try:
            return await client.deploy_contract(
                "con_complex_ledger",
                COMPLEX_LEDGER_SOURCE,
                args={"initial_owner": "alice", "supply": 100},
            )
        finally:
            await client.close()

    with patch.object(
        client,
        "submit_contract",
        AsyncMock(return_value=sentinel),
    ) as submit_contract:
        result = asyncio.run(run_deploy())

    assert result is sentinel
    submit_contract.assert_awaited_once()
    name, submitted_source = submit_contract.await_args.args[:2]
    assert name == "con_complex_ledger"
    assert submitted_source == COMPLEX_LEDGER_SOURCE
    assert submit_contract.await_args.kwargs["args"] == {
        "initial_owner": "alice",
        "supply": 100,
    }


def test_xian_deploy_contract_forwards_to_async_client() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-local-1", wallet=wallet)
    sentinel = object()

    try:
        with patch.object(
            client._async_client,
            "deploy_contract",
            AsyncMock(return_value=sentinel),
        ) as deploy_contract:
            result = client.deploy_contract(
                "con_probe",
                "value = Variable()\n",
                args={"value": 7},
            )
    finally:
        client.close()

    assert result is sentinel
    deploy_contract.assert_awaited_once_with(
        "con_probe",
        "value = Variable()\n",
        args={"value": 7},
    )


def test_xian_async_deploy_contract_has_no_lint_option() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    async def run_deploy():
        try:
            return await client.deploy_contract("con_probe", "value = Variable()\n", lint=True)
        finally:
            await client.close()

    with pytest.raises(TypeError, match="lint"):
        asyncio.run(run_deploy())


def test_xian_async_rejects_non_ed25519_wallets() -> None:
    with pytest.raises(TypeError, match="Ed25519 Xian account"):
        XianAsync(
            "http://node",
            chain_id="xian-local-1",
            wallet=_InvalidWallet(),
        )


def test_xian_rejects_non_ed25519_wallets() -> None:
    with pytest.raises(TypeError, match="Ed25519 Xian account"):
        Xian(
            "http://node",
            chain_id="xian-local-1",
            wallet=_InvalidWallet(),
        )


def test_xian_async_send_tx_reserves_nonces_locally_for_concurrent_calls() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    observed_nonces: list[int] = []

    def _capture_tx(payload: dict, wallet: Wallet, *, vm_profile: str) -> dict:
        observed_nonces.append(payload["nonce"])
        return {"signed": payload["nonce"]}

    async def run_sends() -> None:
        try:
            await asyncio.gather(
                client.send_tx(
                    "currency",
                    "transfer",
                    {"amount": 1, "to": wallet.public_key},
                    chi=100,
                ),
                client.send_tx(
                    "currency",
                    "transfer",
                    {"amount": 2, "to": wallet.public_key},
                    chi=100,
                ),
            )
        finally:
            await client.close()

    with patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)) as get_nonce_async:
        with patch.object(tr, "create_tx", side_effect=_capture_tx):
            with patch.object(
                tr,
                "broadcast_tx_wait_async",
                AsyncMock(return_value={"result": {"code": 0, "hash": "ok"}}),
            ):
                asyncio.run(run_sends())

    get_nonce_async.assert_awaited_with(
        "http://node",
        wallet.public_key,
        session=ANY,
        max_response_bytes=MAX_RESPONSE_BYTES,
    )
    assert sorted(observed_nonces) == [7, 8]


def test_xian_async_send_tx_invalidates_reserved_nonce_after_checktx_failure() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    observed_nonces: list[int] = []

    def _capture_tx(payload: dict, wallet: Wallet, *, vm_profile: str) -> dict:
        observed_nonces.append(payload["nonce"])
        return {"signed": payload["nonce"]}

    async def run_sends() -> None:
        try:
            failed = await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
            )
            succeeded = await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
            )
            return failed, succeeded
        finally:
            await client.close()

    with patch.object(tr, "get_nonce_async", AsyncMock(side_effect=[7, 7])) as get_nonce_async:
        with patch.object(tr, "create_tx", side_effect=_capture_tx):
            with patch.object(
                tr,
                "broadcast_tx_wait_async",
                AsyncMock(
                    side_effect=[
                        {
                            "result": {
                                "code": 7,
                                "log": "bad nonce",
                                "hash": "bad",
                            }
                        },
                        {"result": {"code": 0, "hash": "good"}},
                    ]
                ),
            ):
                failed, succeeded = asyncio.run(run_sends())

    assert failed.admission == "rejected"
    assert failed.submitted is True
    assert succeeded.admission == "accepted"
    assert observed_nonces == [7, 7]
    assert get_nonce_async.await_count == 2


def test_xian_async_send_tx_retries_transport_errors_with_same_nonce() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        retry=RetryPolicy(
            max_attempts=2,
            initial_delay_seconds=0.0,
            max_delay_seconds=0.0,
        )
    )
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=wallet,
        config=config,
    )
    observed_nonces: list[int] = []

    def _capture_tx(payload: dict, wallet: Wallet, *, vm_profile: str) -> dict:
        observed_nonces.append(payload["nonce"])
        return {"signed": payload["nonce"]}

    async def run_send() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
            )
        finally:
            await client.close()

    with patch.object(
        tr,
        "get_nonce_async",
        AsyncMock(return_value=11),
    ) as get_nonce_async:
        with patch.object(tr, "create_tx", side_effect=_capture_tx):
            with patch.object(
                tr,
                "broadcast_tx_wait_async",
                AsyncMock(
                    side_effect=[
                        TransportError("offline"),
                        {"result": {"code": 0, "hash": "abc123"}},
                    ]
                ),
            ) as broadcast_tx_wait_async:
                result = asyncio.run(run_send())

    assert result.submitted is True
    assert result.admission == "accepted"
    assert result.tx_hash == "abc123"
    assert observed_nonces == [11]
    assert get_nonce_async.await_count == 1
    assert broadcast_tx_wait_async.await_count == 2


@pytest.mark.parametrize(
    ("mode", "broadcaster", "admission"),
    [
        ("checktx", "broadcast_tx_wait_async", "accepted"),
        ("async", "broadcast_tx_nowait_async", "unknown"),
    ],
)
def test_xian_async_send_tx_can_wait_for_finalized_receipt(mode, broadcaster, admission) -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    async def run_send() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
                mode=mode,
                wait_for_tx=True,
                timeout_seconds=1.0,
                poll_interval_seconds=0.0,
            )
        finally:
            await client.close()

    with patch.object(
        tr,
        "get_nonce_async",
        AsyncMock(return_value=11),
    ):
        with patch.object(
            tr,
            broadcaster,
            AsyncMock(return_value={"result": {"code": 0, "hash": "abc123"}}),
        ):
            with patch.object(
                tr,
                "get_tx_async",
                AsyncMock(
                    return_value={
                        "result": {
                            "tx": {"payload": {"contract": "currency"}},
                            "tx_result": {"code": 0, "data": {"result": "ok"}},
                        }
                    }
                ),
            ):
                result = asyncio.run(run_send())

    assert result.admission == admission
    assert result.submitted is True
    assert result.finalized is True
    assert result.receipt is not None
    assert result.receipt.success is True


def test_xian_async_send_tx_recovers_receipt_after_broadcast_timeout() -> None:
    wallet = Wallet()
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=wallet,
        config=XianClientConfig(
            retry=RetryPolicy(max_attempts=1),
        ),
    )
    signed_tx = {"signed": True}
    submitted_bytes = b'{ "signed" : true }\n'
    prepared_tx = tr.prepare_transaction(submitted_bytes)
    local_hash = prepared_tx.tx_hash
    broadcast_inputs: list[tr.PreparedTransaction] = []

    async def ambiguous_broadcast(
        _node_url: str,
        submitted_tx: tr.PreparedTransaction,
        *,
        session: object,
        max_response_bytes: int,
    ) -> dict:
        assert session is not None
        assert max_response_bytes == MAX_RESPONSE_BYTES
        broadcast_inputs.append(submitted_tx)
        raise TransportError("Timeout on reading data from socket")

    async def run_send() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
                wait_for_tx=True,
                timeout_seconds=1.0,
                poll_interval_seconds=0.0,
            )
        finally:
            await client.close()

    with patch.object(tr, "get_nonce_async", AsyncMock(return_value=11)):
        with patch.object(tr, "create_tx", MagicMock(return_value=signed_tx)):
            with patch.object(tr, "prepare_transaction", return_value=prepared_tx):
                with patch.object(
                    tr,
                    "broadcast_tx_wait_async",
                    AsyncMock(side_effect=ambiguous_broadcast),
                ):
                    with patch.object(
                        client,
                        "wait_for_tx",
                        AsyncMock(
                            return_value=TransactionReceipt.from_lookup(
                                {
                                    "success": True,
                                    "result": {
                                        "hash": local_hash,
                                        "height": "12",
                                        "index": 0,
                                        "tx_result": {
                                            "code": 0,
                                            "data": {"result": "ok"},
                                        },
                                    },
                                    "execution": {"result": "ok"},
                                }
                            )
                        ),
                    ) as wait_for_tx:
                        result = asyncio.run(run_send())

    assert broadcast_inputs == [prepared_tx]
    assert broadcast_inputs[0].json_bytes == submitted_bytes
    assert broadcast_inputs[0].submitted_bytes == submitted_bytes.hex().encode("ascii")
    wait_for_tx.assert_awaited_once_with(
        local_hash,
        timeout_seconds=1.0,
        poll_interval_seconds=0.0,
    )
    assert result.submitted is True
    assert result.finalized is True
    assert result.tx_hash == local_hash
    assert result.admission == "unknown"
    assert result.receipt is not None
    assert "broadcast response unavailable" in str(result.message)


def test_xian_sync_and_async_send_tx_prepare_identical_submitted_bytes() -> None:
    wallet = Wallet()
    broadcast_inputs: list[tr.PreparedTransaction] = []

    async def capture_broadcast(
        _node_url: str,
        submitted_tx: tr.PreparedTransaction,
        *,
        session: object,
        max_response_bytes: int,
    ) -> dict:
        assert session is not None
        assert max_response_bytes == MAX_RESPONSE_BYTES
        broadcast_inputs.append(submitted_tx)
        return {"result": {"code": 0, "hash": submitted_tx.tx_hash}}

    async def run_async_send() -> TransactionSubmission:
        client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
                nonce=11,
            )
        finally:
            await client.close()

    with patch.object(
        tr,
        "broadcast_tx_wait_async",
        AsyncMock(side_effect=capture_broadcast),
    ):
        async_result = asyncio.run(run_async_send())
        sync_client = Xian("http://node", chain_id="xian-local-1", wallet=wallet)
        try:
            sync_result = sync_client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
                nonce=11,
            )
        finally:
            sync_client.close()

    assert len(broadcast_inputs) == 2
    assert broadcast_inputs[0].json_bytes == broadcast_inputs[1].json_bytes
    assert broadcast_inputs[0].submitted_bytes == broadcast_inputs[1].submitted_bytes
    assert broadcast_inputs[0].tx_hash == broadcast_inputs[1].tx_hash
    assert async_result.tx_hash == broadcast_inputs[0].tx_hash
    assert sync_result.tx_hash == broadcast_inputs[1].tx_hash


def test_xian_async_send_tx_confirms_duplicate_mempool_checktx_only_by_receipt() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    async def run_send() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
                wait_for_tx=True,
                timeout_seconds=1.0,
                poll_interval_seconds=0.0,
            )
        finally:
            await client.close()

    with patch.object(
        tr,
        "get_nonce_async",
        AsyncMock(return_value=11),
    ):
        with patch.object(
            tr,
            "broadcast_tx_wait_async",
            AsyncMock(
                return_value={
                    "result": {
                        "code": 1,
                        "codespace": "mempool",
                        "hash": "abc123",
                        "log": "tx already exists in mempool",
                    }
                }
            ),
        ):
            with patch.object(
                client,
                "wait_for_tx",
                AsyncMock(
                    return_value=TransactionReceipt.from_lookup(
                        {
                            "success": True,
                            "result": {
                                "hash": "abc123",
                                "height": "12",
                                "index": 0,
                                "tx_result": {
                                    "code": 0,
                                    "data": {"result": "ok"},
                                },
                            },
                            "execution": {"result": "ok"},
                        }
                    )
                ),
            ) as wait_for_tx:
                result = asyncio.run(run_send())

    wait_for_tx.assert_awaited_once()
    assert wait_for_tx.await_args.args[0] == result.tx_hash
    assert result.submitted is True
    assert result.finalized is True
    assert result.message == "tx already exists in mempool"
    assert result.admission == "unknown"


def test_xian_async_send_tx_wait_timeout_requires_nonce_reconciliation() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    observed_nonces: list[int] = []

    def _capture_tx(payload: dict, wallet: Wallet, *, vm_profile: str) -> dict:
        observed_nonces.append(payload["nonce"])
        return {"signed": payload["nonce"]}

    async def run_sends() -> TransactionSubmission:
        try:
            with pytest.raises(TxTimeoutError):
                await client.send_tx(
                    "currency",
                    "transfer",
                    {"amount": 1, "to": wallet.public_key},
                    chi=100,
                    wait_for_tx=True,
                    timeout_seconds=1.0,
                    poll_interval_seconds=0.0,
                )
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
            )
        finally:
            await client.close()

    with patch.object(
        tr,
        "get_nonce_async",
        AsyncMock(side_effect=[11, 12]),
    ) as get_nonce_async:
        with patch.object(tr, "create_tx", side_effect=_capture_tx):
            with patch.object(
                tr,
                "broadcast_tx_wait_async",
                AsyncMock(
                    side_effect=[
                        {"result": {"code": 0, "hash": "timed-out"}},
                        {"result": {"code": 0, "hash": "recovered"}},
                    ]
                ),
            ):
                with patch.object(
                    client,
                    "wait_for_tx",
                    AsyncMock(side_effect=TxTimeoutError("not found")),
                ):
                    succeeded = asyncio.run(run_sends())

    assert succeeded.admission == "accepted"
    assert observed_nonces == [11, 12]
    assert get_nonce_async.await_count == 2


def test_xian_async_send_tx_async_mode_reports_submission_without_checktx() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    async def run_send() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
                mode="async",
            )
        finally:
            await client.close()

    with patch.object(
        tr,
        "get_nonce_async",
        AsyncMock(return_value=11),
    ):
        with patch.object(
            tr,
            "broadcast_tx_nowait_async",
            AsyncMock(return_value={"result": {"hash": "abc123"}}),
        ):
            result = asyncio.run(run_send())

    assert result.submitted is True
    assert result.admission == "unknown"
    assert result.finalized is False
    assert result.tx_hash == "abc123"


def test_xian_async_send_tx_commit_mode_does_not_report_finalized_when_checktx_fails() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    async def run_send() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
                chi=100,
                mode="commit",
            )
        finally:
            await client.close()

    with patch.object(
        tr,
        "get_nonce_async",
        AsyncMock(return_value=11),
    ):
        with patch.object(
            tr,
            "broadcast_tx_commit_async",
            AsyncMock(
                return_value={
                    "result": {
                        "hash": "abc123",
                        "height": "0",
                        "check_tx": {
                            "code": 7,
                            "log": "bad nonce",
                        },
                        "tx_result": {
                            "code": 0,
                            "log": "",
                        },
                    }
                }
            ),
        ):
            result = asyncio.run(run_send())

    assert result.submitted is True
    assert result.admission == "rejected"
    assert result.finalized is False
    assert result.message == "bad nonce"


@pytest.mark.parametrize(
    "value, expected",
    [
        (_b64("500"), 500),
        ("AA==", 0),
        (
            _b64("500.000000000000000000000000000001"),
            ContractingDecimal("500.000000000000000000000000000001"),
        ),
    ],
)
def test_native_balance_excludes_simulation_fee_reservation(value, expected) -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    response = {"value": value, "info": "decimal"}
    client._session = _FakeSession(
        post_responses=[_FakeResponse({"result": {"response": response}})]
    )
    simulation = AsyncMock(return_value={"status": 0, "result": "484.9"})
    with patch.object(tr, "simulate_tx_async", simulation):
        assert asyncio.run(client.token().balance_of()) == expected
    simulation.assert_not_awaited()
    assert f"/get/currency.balances:{wallet.public_key}" in client.session.post_calls[0][0]


def test_custom_token_can_compute_a_balance_without_a_balances_key() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")
    client._session = _FakeSession()
    with patch.object(tr, "simulate_tx_async", AsyncMock(return_value={"status": 0, "result": 42})):
        assert asyncio.run(client.get_balance("alice", contract="con_rewards")) == 42


def test_xian_async_get_balance_falls_back_to_abci_query() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": _b64("12.5"),
                            "info": "decimal",
                        }
                    }
                },
            )
        ]
    )

    with patch.object(
        tr,
        "simulate_tx_async",
        AsyncMock(side_effect=RuntimeError("simulation unavailable")),
    ):
        balance = asyncio.run(client.get_balance(contract="con_rewards"))

    assert balance == ContractingDecimal("12.5")


def test_xian_async_get_tx_surfaces_error_payloads() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")

    with patch.object(
        tr,
        "get_tx_async",
        AsyncMock(
            return_value={
                "result": {
                    "tx_result": {
                        "code": 1,
                        "data": {"error": "boom"},
                    }
                }
            }
        ),
    ):

        async def run_get_tx() -> TransactionReceipt:
            try:
                return await client.get_tx("abc123")
            finally:
                await client.close()

        data = asyncio.run(run_get_tx())

    assert data.success is False
    assert data.message == "boom"


@pytest.mark.parametrize(
    "tx_result, message",
    [
        ({"code": 1, "data": {"result": "AssertionError('no')"}}, "AssertionError('no')"),
        ({"code": 1, "data": "raw failure"}, "raw failure"),
        ({"code": 1, "data": None, "log": "node log"}, "node log"),
        ({"code": 1, "data": None}, "Transaction failed"),
    ],
)
def test_xian_async_get_tx_reports_the_failure_message(tx_result, message) -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")

    with patch.object(
        tr, "get_tx_async", AsyncMock(return_value={"result": {"tx_result": tx_result}})
    ):

        async def run_get_tx() -> TransactionReceipt:
            try:
                return await client.get_tx("abc123")
            finally:
                await client.close()

        data = asyncio.run(run_get_tx())

    assert data.success is False
    assert data.message == message


def test_xian_async_get_tx_exposes_transaction_and_execution() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")
    tx = {"payload": {"contract": "currency", "function": "transfer"}}
    execution = {"status": 0, "result": "ok", "chi_used": 7}

    with patch.object(
        tr,
        "get_tx_async",
        AsyncMock(
            return_value={
                "result": {
                    "tx": tx,
                    "tx_result": {
                        "code": 0,
                        "data": execution,
                    },
                }
            }
        ),
    ):

        async def run_get_tx() -> TransactionReceipt:
            try:
                return await client.get_tx("abc123")
            finally:
                await client.close()

        data = asyncio.run(run_get_tx())

    assert data.success is True
    assert data.transaction == tx
    assert data.execution == execution
    assert data.chi_used == 7


def test_transaction_receipt_exposes_chi_used_from_raw_fallbacks() -> None:
    assert (
        TransactionReceipt.from_lookup(
            {
                "success": True,
                "result": {
                    "tx_result": {
                        "code": 0,
                        "data": {"status": 0, "chi_used": "12"},
                    }
                },
            }
        ).chi_used
        == 12
    )

    assert (
        TransactionReceipt.from_lookup(
            {
                "success": True,
                "result": {
                    "tx_result": {
                        "code": 0,
                        "gas_used": "34",
                    }
                },
            }
        ).chi_used
        == 34
    )


def test_v1_xian_async_get_state_decodes_supported_value_shapes() -> None:
    wallet = Wallet()
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=wallet,
        config=XianClientConfig(vm_profile="xian_vm_v1"),
    )
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse({"result": {"response": {"value": "AA=="}}}),
            _FakeResponse({"result": {"response": {"value": _b64("15"), "info": "int"}}}),
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": _b64("12.5"),
                            "info": "decimal",
                        }
                    }
                }
            ),
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": _b64('{"owner":"alice"}'),
                            "info": "dict",
                        }
                    }
                },
            ),
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": _b64("True"),
                            "info": "bool",
                        }
                    }
                },
            ),
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": _b64("True"),
                            "info": "int",
                        }
                    }
                },
            ),
        ]
    )

    assert asyncio.run(client.get_state("currency", "balances", "alice")) is None
    assert asyncio.run(client.get_state("currency", "balances", "alice")) == 15
    assert asyncio.run(client.get_state("currency", "balances", "alice")) == (
        ContractingDecimal("12.5")
    )
    assert asyncio.run(client.get_state("currency", "balances", "alice")) == {
        "owner": "alice",
    }
    assert asyncio.run(client.get_state("currency", "balances", "alice")) is True
    assert asyncio.run(client.get_state("currency", "balances", "alice")) is True


def test_xian_async_get_state_distinguishes_a_nul_string_from_missing_state() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse({"result": {"response": {"value": "AA==", "info": "str"}}}),
            _FakeResponse({"result": {"response": {"value": "AA=="}}}),
            _FakeResponse({"result": {"response": {"value": None, "info": "str"}}}),
        ]
    )

    assert asyncio.run(client.get_state("con_demo", "label")) == "\0"
    assert asyncio.run(client.get_state("con_demo", "missing")) is None
    assert asyncio.run(client.get_state("con_demo", "missing")) is None


def test_v1_xian_async_call_decodes_structured_return_value() -> None:
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=Wallet(),
        config=XianClientConfig(vm_profile="xian_vm_v1"),
    )

    with patch.object(
        client,
        "simulate",
        AsyncMock(
            return_value={
                "status": 0,
                "result": "{'owner': 'alice', 'count': 2}",
            }
        ),
    ):
        result = asyncio.run(client.call("con_example", "get_record", {"record_id": "alice"}))

    assert result == {"owner": "alice", "count": 2}


def test_v1_xian_async_call_decodes_structured_return_value_with_datetime_strings() -> None:
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=Wallet(),
        config=XianClientConfig(vm_profile="xian_vm_v1"),
    )

    with patch.object(
        client,
        "simulate",
        AsyncMock(
            return_value={
                "status": 0,
                "result": (
                    "{'account': 'alice', 'power': 15, "
                    "'registered_at': 2026-03-27 21:57:00, 'left_at': None}"
                ),
            }
        ),
    ):
        result = asyncio.run(client.call("validators", "get_validator", {"account": "alice"}))

    assert result == {
        "account": "alice",
        "power": 15,
        "registered_at": "2026-03-27 21:57:00",
        "left_at": None,
    }


def test_xian_async_get_state_stringifies_non_string_keys() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    with patch.object(
        client,
        "_abci_query_value",
        AsyncMock(return_value=123),
    ) as query:
        result = asyncio.run(client.get_state("con_pairs", "pairs", 1, "reserve0"))

    assert result == 123
    query.assert_awaited_once_with("/get/con_pairs.pairs:1:reserve0")


def test_xian_async_call_returns_plain_string_results() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    with patch.object(
        client,
        "simulate",
        AsyncMock(
            return_value={
                "status": 0,
                "result": "governance",
            }
        ),
    ):
        result = asyncio.run(client.call("zk_registry", "owner", {}))

    assert result == "governance"


def test_xian_async_call_preserves_hex_string_results() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    with patch.object(
        client,
        "simulate",
        AsyncMock(
            return_value={
                "status": 0,
                "result": "0x19b2c45b73b5f3b755f05f76320d13965fc6fb9898b3238ce501bbddc5898972",
            }
        ),
    ):
        result = asyncio.run(client.call("con_private_token", "asset_id", {}))

    assert isinstance(result, str)
    assert result == "0x19b2c45b73b5f3b755f05f76320d13965fc6fb9898b3238ce501bbddc5898972"


def test_xian_async_call_raises_on_failed_simulated_execution() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    with patch.object(
        client,
        "simulate",
        AsyncMock(
            return_value={
                "status": 1,
                "result": "record not found",
            }
        ),
    ):
        with pytest.raises(SimulationError, match="record not found"):
            asyncio.run(
                client.call(
                    "con_example",
                    "get_record",
                    {"record_id": "missing"},
                )
            )


def test_xian_async_send_preserves_decimal_precision() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    with patch.object(
        client,
        "send_tx",
        AsyncMock(return_value={"success": True}),
    ) as send_tx:
        asyncio.run(
            client.send(
                "12345678901234567890.123456789012345678901234567890",
                wallet.public_key,
            )
        )

    kwargs = send_tx.await_args.args[2]
    assert kwargs["amount"] == ContractingDecimal(
        "12345678901234567890.123456789012345678901234567890"
    )


def test_xian_async_approve_preserves_decimal_precision() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    with patch.object(
        client,
        "send_tx",
        AsyncMock(return_value={"success": True}),
    ) as send_tx:
        asyncio.run(
            client.approve(
                "dex",
                amount="12345678901234567890.123456789012345678901234567890",
            )
        )

    kwargs = send_tx.await_args.args[2]
    assert kwargs["amount"] == ContractingDecimal(
        "12345678901234567890.123456789012345678901234567890"
    )


def test_xian_async_get_contract_source_returns_display_source() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {"result": {"response": {"value": _b64("display-code")}}},
            )
        ]
    )

    contract = asyncio.run(client.get_contract_source("currency"))

    assert contract == "display-code"
    assert client._session.post_calls[0][0] == (
        'http://node/abci_query?path="/contract_source/currency"'
    )


def test_xian_async_get_contract_ir_returns_vm_ir() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {"result": {"response": {"value": _b64('{"vm_profile":"xian_vm_v1"}')}}},
            )
        ]
    )

    contract = asyncio.run(client.get_contract_ir("currency"))

    assert contract == '{"vm_profile":"xian_vm_v1"}'


def test_xian_async_get_approved_amount_reads_approvals() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    client.get_state = AsyncMock(return_value=25)

    approved_amount = asyncio.run(client.get_approved_amount("dex"))

    assert approved_amount == 25
    assert client.get_state.await_args.args == (
        "currency",
        "approvals",
        wallet.public_key,
        "dex",
    )


def test_async_token_client_allowance_reads_approvals() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    client.get_state = AsyncMock(return_value=ContractingDecimal("10.0"))

    allowance = asyncio.run(client.token("currency").allowance("con_dex"))

    assert allowance == ContractingDecimal("10.0")
    assert client.get_state.await_args.args == (
        "currency",
        "approvals",
        wallet.public_key,
        "con_dex",
    )


def test_xian_async_get_nodes_returns_remote_ips() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "peers": [
                            {"remote_ip": "10.0.0.1"},
                            {"remote_ip": "10.0.0.2"},
                        ]
                    }
                }
            )
        ]
    )

    assert asyncio.run(client.get_nodes()) == ["10.0.0.1", "10.0.0.2"]


def test_xian_async_exposes_perf_status_as_typed_model() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": _b64(
                                '{"enabled":true,"execution_mode":"xian_vm_v1","node_name":"node-0","chain_id":"xian-local-1","global_metrics":{},"recent_blocks":[]}'
                            ),
                            "info": "dict",
                        }
                    }
                }
            )
        ]
    )

    status = asyncio.run(client.get_perf_status())

    assert isinstance(status, PerformanceStatus)
    assert status.enabled is True
    assert status.execution_mode == "xian_vm_v1"


def test_xian_async_exposes_bds_status_as_typed_model() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": _b64(
                                '{"worker_running":true,"catchup_running":false,"catching_up":true,"index_ready":true,"db_status":"ok","spool_total_bytes":921,"current_block_height":42,"height_lag":1,"indexed":{"indexed_height":41},"spool_pending_count":0,"alerts":[]}'
                            ),
                            "info": "dict",
                        }
                    }
                }
            )
        ]
    )

    status = asyncio.run(client.get_bds_status())

    assert isinstance(status, BdsStatus)
    assert status.worker_running is True
    assert status.catching_up is True
    assert status.current_block_height == 42
    assert status.indexed_height == 41
    assert status.index_ready is True
    assert status.db_status == "ok"
    assert status.spool_total_bytes == 921
    assert status.queue_depth is None
    assert BdsStatus.from_dict({"queue_depth": 2}).queue_depth == 2


def test_xian_async_exposes_developer_rewards_as_typed_model() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": _b64(
                                '{"recipient_key":"alice","total_rewards":"42.5","reward_count":6,"tx_count":4,"contract_count":3,"first_block_height":7,"last_block_height":12,"first_reward_at":"2026-01-01T00:00:07+00:00","last_reward_at":"2026-01-01T00:00:12+00:00"}'
                            ),
                            "info": "dict",
                        }
                    }
                }
            )
        ]
    )

    summary = asyncio.run(client.get_developer_rewards("alice"))

    assert isinstance(summary, DeveloperRewardSummary)
    assert summary.recipient_key == "alice"
    assert summary.total_rewards == "42.5"
    assert summary.tx_count == 4


@pytest.mark.parametrize(
    ("address", "include_zero", "suffix"),
    [
        ("alice", False, ""),
        ("alice", True, "/include_zero=true"),
        ("team/include_zero=true", False, "/include_zero=false"),
        ("team/offset=9", False, "/include_zero=false"),
        ("/team//treasury/", False, "/include_zero=false"),
        ("team/include_zero=false", True, "/include_zero=true"),
    ],
)
def test_token_balance_options_are_separate_from_the_account(
    address: str, include_zero: bool, suffix: str
) -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")
    with patch.object(client, "_abci_query_value", AsyncMock(return_value={"items": []})) as query:
        asyncio.run(
            client.get_token_balances(address, limit=3, offset=2, include_zero=include_zero)
        )
    query.assert_awaited_once_with(f"/token_balances/{address}/limit=3/offset=2{suffix}")


def test_xian_async_exposes_token_balances_as_typed_page() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    with patch.object(
        client,
        "_abci_query_value",
        AsyncMock(
            return_value={
                "available": True,
                "address": "alice",
                "items": [
                    {
                        "contract": "currency",
                        "balance": "12.5",
                        "name": '"Xian"',
                        "symbol": '"XIAN"',
                        "logo_url": '"https://example.com/xian.svg"',
                        "last_tx_hash": "TX-1",
                        "last_block_height": 12,
                        "updated_at": "2026-04-02T12:00:00Z",
                    }
                ],
                "total": 1,
                "limit": 25,
                "offset": 5,
            }
        ),
    ) as query:
        page = asyncio.run(
            client.get_token_balances(
                "alice",
                limit=25,
                offset=5,
                include_zero=True,
            )
        )

    assert isinstance(page, TokenBalancePage)
    assert page.available is True
    assert page.address == "alice"
    assert page.total == 1
    assert page.items == [
        TokenBalance(
            contract="currency",
            balance="12.5",
            name="Xian",
            symbol="XIAN",
            logo_url="https://example.com/xian.svg",
            last_tx_hash="TX-1",
            last_block_height=12,
            updated_at="2026-04-02T12:00:00Z",
            raw={
                "contract": "currency",
                "balance": "12.5",
                "name": '"Xian"',
                "symbol": '"XIAN"',
                "logo_url": '"https://example.com/xian.svg"',
                "last_tx_hash": "TX-1",
                "last_block_height": 12,
                "updated_at": "2026-04-02T12:00:00Z",
            },
        )
    ]
    query.assert_awaited_once_with("/token_balances/alice/limit=25/offset=5/include_zero=true")


def test_xian_async_exposes_token_contracts_as_typed_page() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    with patch.object(
        client,
        "_abci_query_value",
        AsyncMock(
            return_value={
                "available": True,
                "items": [
                    {
                        "contract": "currency",
                        "name": '"Xian"',
                        "symbol": '"XIAN"',
                        "logo_url": '"https://example.com/xian.svg"',
                        "last_tx_hash": "TX-1",
                        "submitted_at_block": "12",
                        "submitted_at": "2026-04-02T12:00:00Z",
                    }
                ],
                "total": 1,
                "limit": 25,
                "offset": 5,
            }
        ),
    ) as query:
        page = asyncio.run(client.get_token_contracts(limit=25, offset=5))

    assert isinstance(page, TokenContractPage)
    assert page.available is True
    assert page.total == 1
    assert page.items == [
        TokenContract(
            contract="currency",
            name="Xian",
            symbol="XIAN",
            logo_url="https://example.com/xian.svg",
            last_tx_hash="TX-1",
            submitted_at_block=12,
            submitted_at="2026-04-02T12:00:00Z",
            raw={
                "contract": "currency",
                "name": '"Xian"',
                "symbol": '"XIAN"',
                "logo_url": '"https://example.com/xian.svg"',
                "last_tx_hash": "TX-1",
                "submitted_at_block": "12",
                "submitted_at": "2026-04-02T12:00:00Z",
            },
        )
    ]
    query.assert_awaited_once_with("/token_contracts/limit=25/offset=5")


def test_indexed_transaction_uses_canonical_tx_hash_field() -> None:
    tx = IndexedTransaction.from_dict(
        {
            "tx_hash": "TX-1",
            "block_height": 12,
            "sender": "alice",
            "nonce": 3,
            "contract": "currency",
            "function": "transfer",
            "success": True,
            "chi_used": 68,
        }
    )

    assert tx.tx_hash == "TX-1"


def test_xian_async_list_dex_candles_builds_bds_query_and_models() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    with patch.object(
        client,
        "_abci_query_value",
        AsyncMock(
            return_value={
                "available": True,
                "pair_id": 7,
                "interval_seconds": 300,
                "items": [
                    {
                        "pair_id": 7,
                        "source": "xian_pairs_v1",
                        "market_id": "7",
                        "bucket_start": "2026-01-01T00:00:00Z",
                        "bucket_end": "2026-01-01T00:05:00Z",
                        "open": "1.0",
                        "high": "1.5",
                        "low": "0.9",
                        "close": "1.4",
                        "volume_token0": "12.5",
                        "volume_token1": "17.5",
                        "trade_count": 2,
                        "first_block_height": 100,
                        "last_block_height": 101,
                        "first_event_id": 40,
                        "last_event_id": 41,
                    }
                ],
            }
        ),
    ) as query:
        items = asyncio.run(
            client.list_dex_candles(
                7,
                source="xian_pairs_v1",
                interval="5m",
                limit=25,
                offset=0,
                start=datetime(2026, 1, 1, tzinfo=timezone.utc),
                end=1767225900,
            )
        )

    assert items == [
        DexCandle(
            source="xian_pairs_v1",
            market_id="7",
            pair_id=7,
            bucket_start="2026-01-01T00:00:00Z",
            bucket_end="2026-01-01T00:05:00Z",
            open="1.0",
            high="1.5",
            low="0.9",
            close="1.4",
            volume_token0="12.5",
            volume_token1="17.5",
            trade_count=2,
            first_block_height=100,
            last_block_height=101,
            first_event_id=40,
            last_event_id=41,
            raw={
                "pair_id": 7,
                "source": "xian_pairs_v1",
                "market_id": "7",
                "bucket_start": "2026-01-01T00:00:00Z",
                "bucket_end": "2026-01-01T00:05:00Z",
                "open": "1.0",
                "high": "1.5",
                "low": "0.9",
                "close": "1.4",
                "volume_token0": "12.5",
                "volume_token1": "17.5",
                "trade_count": 2,
                "first_block_height": 100,
                "last_block_height": 101,
                "first_event_id": 40,
                "last_event_id": 41,
            },
        )
    ]
    query.assert_awaited_once_with(
        "/dex_candles/7/interval=5m/limit=25/source=xian_pairs_v1/start=1767225600/end=1767225900"
    )


def test_xian_async_candle_page_preserves_microsecond_bounds() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")
    start = datetime.fromisoformat("2026-01-01T01:00:00.123456+01:00")
    end = datetime.fromisoformat("2026-01-01T01:00:00.987654+01:00")

    with patch.object(client, "_abci_query_value", AsyncMock(return_value={"items": []})) as query:
        page = asyncio.run(client.get_dex_candle_page(7, start=start, end=end))

    assert page.items == []
    query.assert_awaited_once_with(
        "/dex_candles/7/interval=1m/limit=100/"
        "start=2026-01-01T00:00:00.123456Z/end=2026-01-01T00:00:00.987654Z"
    )


@pytest.mark.parametrize("offset", [1, -1])
def test_xian_async_candle_page_rejects_nonzero_offsets(offset: int) -> None:
    client = XianAsync("http://node", chain_id="xian-local-1")
    with patch.object(client, "_abci_query_value", AsyncMock()) as query:
        with pytest.raises(ValueError, match="next_before"):
            asyncio.run(client.get_dex_candle_page(7, offset=offset))
    query.assert_not_awaited()


def test_xian_async_list_events_falls_back_to_graphql() -> None:
    client = XianAsync("http://127.0.0.1:26657", chain_id="xian-local-1")
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": None,
                            "info": None,
                        }
                    }
                }
            ),
            _FakeResponse(
                {
                    "data": {
                        "allEvents": {
                            "edges": [
                                {
                                    "node": _graphql_event_node(
                                        11,
                                        tx_hash="TX-11",
                                        data_indexed={"to": "bob"},
                                        data={"amount": "5", "to": "bob"},
                                    )
                                },
                                {
                                    "node": _graphql_event_node(
                                        12,
                                        tx_hash="TX-12",
                                        data_indexed={"to": "carol"},
                                        data={"amount": "7", "to": "carol"},
                                        block_height=13,
                                    )
                                },
                            ]
                        }
                    }
                }
            ),
        ]
    )

    events = asyncio.run(client.list_events("currency", "Transfer", limit=2, after_id=10))

    assert [event.id for event in events] == [11, 12]
    assert events[0].tx_hash == "TX-11"
    assert events[0].block_height == 12
    assert (events[0].tx_index, events[0].event_index) == (3, 0)
    graphql_call = client.session.post_calls[1]
    assert "id: rowId" in graphql_call[1]["json"]["query"]
    assert graphql_call[0] == "http://127.0.0.1:26657/graphql"
    assert graphql_call[1]["json"]["variables"] == {
        "contract": "currency",
        "event": "Transfer",
        "limit": 2,
        "afterId": "10",
    }


@pytest.mark.parametrize("ids", [[], [9]])
def test_xian_async_event_fallback_uses_the_configured_sidecar_and_newest_first(ids) -> None:
    client = XianAsync(
        "http://127.0.0.1:26657",
        chain_id="xian-local-1",
        config=XianClientConfig(graphql_url="http://127.0.0.1:5000/graphql"),
    )
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse({"result": {"response": {"value": None}}}),
            _FakeResponse({"data": _tx_event_page(ids)}),
        ]
    )

    events = asyncio.run(client.list_events("currency", "Transfer", limit=2))
    assert [(e.block_height, e.tx_index, e.event_index) for e in events] == [
        (12, 3, i - 1) for i in ids
    ]
    url, request = client.session.post_calls[1]
    assert url == "http://127.0.0.1:5000/graphql"
    assert "orderBy: ROW_ID_DESC" in request["json"]["query"]


def test_xian_async_get_events_for_tx_falls_back_to_graphql() -> None:
    client = XianAsync("http://127.0.0.1:26657", chain_id="xian-local-1")
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "value": None,
                            "info": None,
                        }
                    }
                }
            ),
            _FakeResponse(
                {
                    "data": {
                        "allEvents": {
                            "pageInfo": {"hasNextPage": False, "endCursor": "last"},
                            "edges": [
                                {
                                    "node": _graphql_event_node(
                                        21,
                                        tx_hash="TX-21",
                                        data_indexed={"to": "bob"},
                                        data={"amount": "5", "to": "bob"},
                                    )
                                },
                                {
                                    "node": _graphql_event_node(
                                        22,
                                        tx_hash="TX-21",
                                        contract="con_staking_v1",
                                        event_index=1,
                                        event="Withdraw",
                                        data_indexed={"address": "bob"},
                                        data={"amount": "5"},
                                    )
                                },
                            ],
                        }
                    }
                }
            ),
        ]
    )

    events = asyncio.run(client.get_events_for_tx("TX-21"))

    assert [(event.id, event.contract, event.event) for event in events] == [
        (21, "currency", "Transfer"),
        (22, "con_staking_v1", "Withdraw"),
    ]
    assert [(e.block_height, e.tx_index, e.event_index) for e in events] == [
        (12, 3, 0),
        (12, 3, 1),
    ]
    graphql_call = client.session.post_calls[1]
    assert graphql_call[0] == "http://127.0.0.1:26657/graphql"
    assert graphql_call[1]["json"]["variables"] == {"txHash": "TX-21"}


def _tx_event_page(ids, cursor=None):
    return {
        "allEvents": {
            "edges": [
                {"node": _graphql_event_node(i, tx_hash="TX-1", event_index=i - 1)} for i in ids
            ],
            "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
        }
    }


def test_transaction_event_fallback_reads_beyond_the_index_page_limit():
    client = XianAsync("http://127.0.0.1:26657")
    client._abci_query_value = AsyncMock(side_effect=AbciError("no index"))
    client._graphql_query = AsyncMock(
        side_effect=[_tx_event_page(range(1, 1001), "next"), _tx_event_page([1001])]
    )
    events = asyncio.run(client.get_events_for_tx("TX-1"))
    assert [event.id for event in events] == list(range(1, 1002))
    assert [event.event_index for event in events] == list(range(1001))
    assert client._graphql_query.await_args.kwargs["variables"] == {
        "txHash": "TX-1",
        "after": "next",
    }


@pytest.mark.parametrize("event_id", [0, 1, 2, 2.5, True, False, None, "3.5", " "])
def test_transaction_event_fallback_rejects_invalid_or_repeated_rows(event_id):
    client = XianAsync("http://127.0.0.1:26657")
    client._abci_query_value = AsyncMock(return_value=None)
    last = _tx_event_page([3])
    last["allEvents"]["edges"][0]["node"]["id"] = event_id
    client._graphql_query = AsyncMock(side_effect=[_tx_event_page([1, 2], "next"), last])
    with pytest.raises(XianException, match="GraphQL event"):
        asyncio.run(client.get_events_for_tx("TX-1"))


@pytest.mark.parametrize("edge", [None, {}, {"node": None}])
def test_event_fallback_refuses_to_skip_a_missing_payment(edge):
    client = XianAsync("http://127.0.0.1:26657")
    client._abci_query_value = AsyncMock(return_value=None)
    page = _tx_event_page([5, 7])
    page["allEvents"]["edges"].insert(1, edge)
    client._graphql_query = AsyncMock(return_value=page)
    with pytest.raises(XianException, match="GraphQL event"):
        asyncio.run(client.list_events("currency", "Transfer", after_id=4))


@pytest.mark.parametrize(
    "ids, after_id", [([3, 5], 3), ([4, 4], 3), ([5, 4], 3), ([5, 6], None), ([5, 5], None)]
)
def test_event_fallback_rejects_an_inconsistent_page_order(ids, after_id):
    client = XianAsync("http://127.0.0.1:26657")
    client._abci_query_value = AsyncMock(return_value=None)
    client._graphql_query = AsyncMock(return_value=_tx_event_page(ids))
    with pytest.raises(XianException, match="GraphQL event"):
        asyncio.run(client.list_events("currency", "Transfer", after_id=after_id))


@pytest.mark.parametrize("ids", [(4, 5), (5, 5), (6, 5), (5, None), (5, 5.5), (5, True)])
def test_native_event_page_is_validated_before_applying_any_payment(ids):
    client = XianAsync("http://node")
    client._abci_query_value = AsyncMock(return_value=[{"id": value} for value in ids])
    applied = []
    projector = EventProjector(
        client=client,
        event_sources=[EventSource("currency", "Transfer")],
        get_cursor=lambda _: 4,
        apply_event=lambda event, _: applied.append(event.id),
    )
    with pytest.raises(RpcError, match="event ID"):
        asyncio.run(projector.sync_once())
    assert applied == []


def test_native_event_list_accepts_gaps_and_keeps_newest_first_reads():
    client = XianAsync("http://node")
    rows = [{"id": 5}, {"id": 2**53 + 7}]
    client._abci_query_value = AsyncMock(side_effect=[rows, [], rows[::-1]])

    def ids(after_id=None):
        events = asyncio.run(client.list_events("currency", "Transfer", after_id=after_id))
        return [event.id for event in events]

    assert ids(4) == [5, 2**53 + 7]
    assert ids(2**53 + 7) == []
    assert ids() == [2**53 + 7, 5]


@pytest.mark.parametrize("after_id", [float("nan"), 1.5, float("inf"), True])
def test_invalid_event_cursor_cannot_fall_back_to_newest_first(after_id):
    client = XianAsync("http://node")
    client._abci_query_value = AsyncMock(return_value=[])
    with pytest.raises(ValueError, match="cursor"):
        asyncio.run(client.list_events("currency", "Transfer", after_id=after_id))
    with pytest.raises(ValueError, match="cursor"):
        asyncio.run(client.event_page("currency", "Transfer", after_id=after_id))
    with pytest.raises(ValueError, match="cursor"):
        asyncio.run(anext(client.watch_events("currency", "Transfer", after_id=after_id)))
    client._abci_query_value.assert_not_awaited()


def test_event_fallback_preserves_bigint_text_and_gaps():
    client = XianAsync("http://127.0.0.1:26657")
    client._abci_query_value = AsyncMock(return_value=None)
    page = _tx_event_page([2, 1])
    ids = [2**53 + 7, 2**53 + 1]
    for event_id, edge in zip(ids, page["allEvents"]["edges"], strict=True):
        edge["node"]["id"] = str(event_id)
    client._graphql_query = AsyncMock(return_value=page)
    events = asyncio.run(client.list_events("currency", "Transfer"))
    assert [event.id for event in events] == ids


@pytest.mark.parametrize(
    "field,value",
    [
        ("pageInfo", None),
        ("pageInfo", {"hasNextPage": "false", "endCursor": "next"}),
        ("edges", None),
    ],
)
def test_transaction_event_fallback_rejects_an_incomplete_page(field, value):
    client = XianAsync("http://127.0.0.1:26657")
    client._abci_query_value = AsyncMock(return_value=None)
    page = _tx_event_page([1])
    page["allEvents"][field] = value
    client._graphql_query = AsyncMock(side_effect=[page, _tx_event_page([2])])
    with pytest.raises(XianException, match="GraphQL event"):
        asyncio.run(client.get_events_for_tx("TX-1"))
    client._graphql_query.assert_awaited_once()


def test_transaction_event_fallback_rejects_a_stalled_cursor():
    client = XianAsync("http://127.0.0.1:26657")
    client._abci_query_value = AsyncMock(return_value=None)
    client._graphql_query = AsyncMock(
        side_effect=[_tx_event_page([1], "same"), _tx_event_page([2], "same")]
    )
    with pytest.raises(XianException, match="cursor"):
        asyncio.run(client.get_events_for_tx("TX-1"))


def test_transaction_event_fallback_shares_the_response_limit_across_pages():
    first = {"data": _tx_event_page([1], "next")}
    second = {"data": _tx_event_page([2])}
    config = XianClientConfig(
        transport=TransportConfig(max_response_bytes=len(json.dumps(first)) + 5)
    )
    session = _FakeSession(post_responses=[_FakeResponse(first), _FakeResponse(second)])
    client = XianAsync("http://127.0.0.1:26657", session=session, config=config)
    client._abci_query_value = AsyncMock(return_value=None)
    with pytest.raises(ResponseTooLargeError):
        asyncio.run(client.get_events_for_tx("TX-1"))
    assert len(session.post_calls) == 2


def test_sync_client_reuses_background_runtime_until_closed() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-local-1", wallet=wallet)
    client._async_client.get_balance = AsyncMock(return_value=42)
    client._async_client.close = AsyncMock()

    assert client.get_balance() == 42
    assert client.get_balance() == 42
    client._async_client.close.assert_not_awaited()

    client.close()
    client._async_client.close.assert_awaited_once()


def test_sync_client_exposes_token_balances() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-local-1", wallet=wallet)
    page = TokenBalancePage(
        available=True,
        address=wallet.public_key,
        items=[],
        total=0,
        limit=100,
        offset=0,
        raw={},
    )
    client._async_client.get_token_balances = AsyncMock(return_value=page)
    client._async_client.close = AsyncMock()

    assert client.get_token_balances() == page

    client.close()


def test_sync_client_exposes_token_contracts() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-local-1", wallet=wallet)
    page = TokenContractPage(
        available=True,
        items=[],
        total=0,
        limit=100,
        offset=0,
        raw={},
    )
    client._async_client.get_token_contracts = AsyncMock(return_value=page)
    client._async_client.close = AsyncMock()

    assert client.get_token_contracts() == page

    client.close()


def test_sync_client_context_manager_closes_async_client() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-local-1", wallet=wallet)
    client._async_client.get_balance = AsyncMock(return_value=42)
    client._async_client.close = AsyncMock()

    with client as managed:
        assert managed.get_balance() == 42

    client._async_client.close.assert_awaited_once()


def test_sync_client_installs_delegates_for_public_async_api() -> None:
    public_async_methods = {
        name
        for name, method in inspect.getmembers(XianAsync)
        if not name.startswith("_")
        and name != "close"
        and (inspect.iscoroutinefunction(method) or inspect.isasyncgenfunction(method))
    }

    missing_methods = sorted(
        name for name in public_async_methods if not callable(getattr(Xian, name, None))
    )

    assert missing_methods == []


def test_sync_client_rejects_calls_inside_running_loop() -> None:
    client = Xian("http://node", chain_id="xian-local-1", wallet=Wallet())

    async def invoke() -> None:
        coroutine = client._async_client.get_balance()
        try:
            with pytest.raises(RuntimeError, match="Use XianAsync directly"):
                client._run_async(coroutine)
        finally:
            coroutine.close()

    asyncio.run(invoke())


def test_xian_async_get_node_status_returns_typed_model() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", wallet=wallet)

    async def run_status() -> NodeStatus:
        try:
            return await client.get_node_status()
        finally:
            await client.close()

    payload = {
        "result": {
            "node_info": {
                "id": "NODE-1",
                "moniker": "validator-1",
                "network": "xian-testnet",
            },
            "sync_info": {
                "latest_block_height": "12",
                "latest_block_hash": "BLOCK-12",
                "latest_app_hash": "APP-12",
                "latest_block_time": "2026-03-23T12:00:00Z",
                "catching_up": False,
            },
        }
    }

    with patch.object(
        tr,
        "request_json_async",
        AsyncMock(return_value=payload),
    ):
        status = asyncio.run(run_status())

    assert status.node_id == "NODE-1"
    assert status.moniker == "validator-1"
    assert status.network == "xian-testnet"
    assert status.latest_block_height == 12
    assert status.latest_block_hash == "BLOCK-12"
    assert status.latest_app_hash == "APP-12"
    assert status.catching_up is False


def test_status_distinguishes_replica_from_validator_and_preserves_unknown_sync():
    result = {
        "node_info": {"version": "xian-malachite/0.1.0"},
        "sync_info": {"catching_up": "unknown"},
        "signing": {"mode": "replica", "expected": False},
        "validator_info": None,
    }
    replica = NodeStatus.from_status_response({"result": result})
    assert replica.catching_up is None
    assert replica.version == "xian-malachite/0.1.0"
    assert replica.signing == result["signing"]
    assert replica.validator_info is None
    result.update(
        signing={"mode": "remote", "expected": True},
        validator_info={"address": "ABC", "voting_power": "12"},
    )
    validator = NodeStatus.from_status_response({"result": result})
    assert validator.validator_info == result["validator_info"]
    assert validator.signing == result["signing"]


def test_xian_async_watch_blocks_yields_new_blocks_from_rpc() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", wallet=wallet)

    async def run_watch() -> list[IndexedBlock]:
        try:
            blocks: list[IndexedBlock] = []
            async for block in client.watch_blocks(
                start_height=12,
                poll_interval_seconds=0.01,
            ):
                blocks.append(block)
                if len(blocks) == 2:
                    break
            return blocks
        finally:
            await client.close()

    with patch.object(
        client,
        "get_node_status",
        AsyncMock(
            return_value=NodeStatus(
                node_id="NODE-1",
                moniker="validator-1",
                network="xian-testnet",
                latest_block_height=13,
                latest_block_hash="BLOCK-13",
                latest_app_hash="APP-13",
                latest_block_time_iso="2026-03-23T12:00:13Z",
                catching_up=False,
                raw={},
            )
        ),
    ):
        with patch.object(
            client,
            "_get_live_block",
            AsyncMock(
                side_effect=[
                    IndexedBlock(
                        height=12,
                        block_hash="BLOCK-12",
                        tx_count=1,
                        app_hash="APP-12",
                        block_time_iso="2026-03-23T12:00:12Z",
                        raw={},
                    ),
                    IndexedBlock(
                        height=13,
                        block_hash="BLOCK-13",
                        tx_count=2,
                        app_hash="APP-13",
                        block_time_iso="2026-03-23T12:00:13Z",
                        raw={},
                    ),
                ]
            ),
        ):
            blocks = asyncio.run(run_watch())

    assert [block.height for block in blocks] == [12, 13]
    assert [block.tx_count for block in blocks] == [1, 2]


def test_watch_blocks_reports_history_pruned_before_the_next_block() -> None:
    client = XianAsync("http://node")

    def tip(height, floor):
        return NodeStatus.from_status_response(
            {
                "result": {
                    "sync_info": {"latest_block_height": height, "earliest_block_height": floor}
                }
            }
        )

    block = IndexedBlock.from_dict({"height": 12})

    async def watch() -> None:
        async with client:
            stream = client.watch_blocks(start_height=12, poll_interval_seconds=0.01)
            async with asyncio.timeout(1):
                assert await anext(stream) == block
                with pytest.raises(RpcError, match="Block 13 is below the retained height 14"):
                    await anext(stream)

    with (
        patch.object(
            client, "get_node_status", AsyncMock(side_effect=[tip(12, "12"), tip(16, "14")])
        ),
        patch.object(client, "_get_live_block", AsyncMock(return_value=block)) as read_block,
    ):
        asyncio.run(watch())
    read_block.assert_awaited_once_with(12)


def test_watch_blocks_rejects_an_rpc_response_for_another_height() -> None:
    client = XianAsync("http://node")
    tip = NodeStatus.from_status_response(
        {"result": {"sync_info": {"latest_block_height": "16", "earliest_block_height": "12"}}}
    )
    payload = {"result": {"blocks": [{"block": {"header": {"height": "14"}}}]}}

    async def watch() -> None:
        async with client:
            stream = client.watch_blocks(start_height=12)
            with pytest.raises(RpcError, match="returned height 14 for requested block 12"):
                await anext(stream)

    with (
        patch.object(client, "get_node_status", AsyncMock(return_value=tip)),
        patch.object(tr, "request_json_async", AsyncMock(return_value=payload)),
    ):
        asyncio.run(watch())


def test_xian_async_get_block_falls_back_to_live_rpc_when_index_is_missing() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", wallet=wallet)
    live_block = IndexedBlock(
        height=12,
        block_hash="BLOCK-12",
        tx_count=1,
        app_hash="APP-12",
        block_time_iso="2026-03-23T12:00:12Z",
        raw={},
    )

    async def run_get_block() -> IndexedBlock | None:
        try:
            return await client.get_block(12)
        finally:
            await client.close()

    with (
        patch.object(
            client,
            "_abci_query_value",
            AsyncMock(side_effect=AbciError("Unknown query path: block")),
        ) as indexed_query,
        patch.object(client, "_get_live_block", AsyncMock(return_value=live_block)) as live_query,
    ):
        block = asyncio.run(run_get_block())

    assert block == live_block
    indexed_query.assert_awaited_once_with("/block/12")
    live_query.assert_awaited_once_with(12)


def test_indexed_block_rejects_another_height():
    client = XianAsync("http://node")
    with patch.object(client, "_abci_query_value", AsyncMock(return_value={"height": 13})):
        with pytest.raises(RpcError, match="returned height 13 for requested block 12"):
            asyncio.run(client.get_block(12))


def test_live_block_uses_finalized_hash_and_preserves_raw_block():
    item = {
        "block_id": {"hash": "AB" * 32},
        "block": {
            "header": {"height": "12", "app_hash": "01" * 32, "time": "now"},
            "data": {"txs": ["AQ=="]},
        },
        "block_results": {"height": "12", "app_hash": base64.b64encode(b"\xab" * 32).decode()},
    }
    client = XianAsync("http://node", session=_FakeSession())
    read = AsyncMock(return_value={"result": {"blocks": [item]}})
    with (
        patch.object(
            client,
            "_abci_query_value",
            AsyncMock(side_effect=AbciError("Unknown query path: block")),
        ),
        patch.object(tr, "request_json_async", read),
    ):
        block = asyncio.run(client.get_block(12))
    assert read.await_args.args[1] == "http://node/committed_blocks?after_height=11&limit=1"
    assert block.app_hash == "AB" * 32
    assert block.raw["result"]["block"]["header"]["app_hash"] == "01" * 32
    assert (block.height, block.tx_count, block.block_time_iso) == (12, 1, "now")


@pytest.mark.parametrize(
    "results",
    [
        {"height": "13", "app_hash": base64.b64encode(bytes(32)).decode()},
        {"height": "12", "app_hash": "AQ=="},
        {"height": "12", "app_hash": "!" + base64.b64encode(bytes(32)).decode()},
    ],
)
def test_live_block_rejects_mismatched_or_invalid_results(results):
    item = {
        "block_id": {"hash": "AB" * 32},
        "block": {"header": {"height": "12"}, "data": {"txs": []}},
        "block_results": results,
    }
    client = XianAsync("http://node", session=_FakeSession())
    with patch.object(
        tr, "request_json_async", AsyncMock(return_value={"result": {"blocks": [item]}})
    ):
        with pytest.raises(RpcError):
            asyncio.run(client._get_live_block(12))


def test_live_read_at_tip_returns_none_but_rejects_malformed_pages():
    client = XianAsync("http://node", session=_FakeSession())
    read = AsyncMock(
        side_effect=[{"result": {"blocks": []}}, {"result": {}}, {"result": {"blocks": [{}, {}]}}]
    )
    with patch.object(tr, "request_json_async", read):
        assert asyncio.run(client._get_live_block(12)) is None
        for _ in range(2):
            with pytest.raises(RpcError, match="Invalid committed block"):
                asyncio.run(client._get_live_block(12))


def test_xian_async_get_block_by_hash_checks_the_returned_identity() -> None:
    client = XianAsync("http://node")
    indexed = AsyncMock(return_value={"height": 12, "block_hash": "CD" * 32})
    with patch.object(client, "_abci_query_value", indexed):
        with pytest.raises(RpcError, match="different block hash"):
            asyncio.run(client.get_block_by_hash("AB" * 32))


def test_well_formed_non_object_broadcast_preserves_submission_identity() -> None:
    calls = _FakeSession(post_responses=[_FakeResponse([])])
    config = XianClientConfig(retry=RetryPolicy(max_attempts=1))
    client = XianAsync("http://node", chain_id="local", config=config, session=calls)
    with pytest.raises(TransportError, match="JSON object") as failure:
        asyncio.run(client.send_tx("currency", "transfer", {}, chi=100, nonce=0))

    assert failure.value.details["nonce"] == 0
    submitted = calls.post_calls[0][1]["json"]["params"]["tx"]
    assert (
        failure.value.details["tx_hash"]
        == hashlib.sha256(base64.b64decode(submitted)).hexdigest().upper()
    )


def test_native_block_hash_lookup_explains_when_bds_is_required() -> None:
    client = XianAsync("http://node", session=_FakeSession())
    with patch.object(
        client,
        "_abci_query_value",
        AsyncMock(side_effect=AbciError("Unknown query path: block_by_hash")),
    ):
        with pytest.raises(RpcError, match="requires BDS"):
            asyncio.run(client.get_block_by_hash("AB" * 32))


def test_indexed_block_hash_lookup_uses_the_node_hash_format() -> None:
    expected_hash = "AB" * 32
    client = XianAsync("http://node")
    query = AsyncMock(return_value={"height": 12, "block_hash": expected_hash})

    with patch.object(client, "_abci_query_value", query):
        assert (
            asyncio.run(client.get_block_by_hash("0x" + expected_hash.lower())).block_hash
            == expected_hash
        )

    query.assert_awaited_once_with(f"/block_by_hash/{expected_hash}")


@pytest.mark.parametrize("delay", [float("nan"), float("inf"), True, -1, 0])
def test_invalid_watch_interval_fails_before_network_io(delay):
    session = _FakeWebSocketSession(connect_error=RpcError("unexpected connection"))
    client = XianAsync(
        "http://node",
        session=session,
        config=XianClientConfig(watcher=WatcherConfig(mode="poll", poll_interval_seconds=delay)),
    )
    client.list_events = AsyncMock(side_effect=AssertionError("unexpected index read"))
    client.get_node_status = AsyncMock(side_effect=AssertionError("unexpected status read"))
    for stream in (
        client.watch_events("currency", "Transfer"),
        client.watch_blocks(poll_interval_seconds=delay),
        client.watch_live_events("currency", "Transfer", poll_interval_seconds=delay),
    ):
        with pytest.raises(ValueError, match="poll_interval_seconds"):
            asyncio.run(anext(stream))
    with pytest.raises(ValueError, match="poll_interval_seconds"):
        EventProjector(
            client=client,
            event_sources=[EventSource("currency", "Transfer")],
            get_cursor=lambda _: 0,
            apply_event=lambda *_: True,
        )
    assert not session.ws_connect_calls


@pytest.mark.parametrize("limit", [True, float("inf"), 1.5, 0])
def test_invalid_watch_batch_fails_before_reading_an_unintended_page(limit):
    client = XianAsync("http://node", config=XianClientConfig(watcher=WatcherConfig(mode="poll")))
    client.list_events = AsyncMock(side_effect=AssertionError("unexpected index read"))
    with pytest.raises(ValueError, match="limit"):
        asyncio.run(anext(client.watch_events("currency", "Transfer", limit=limit)))
    with pytest.raises(ValueError, match="limit"):
        EventProjector(
            client=client,
            event_sources=[EventSource("currency", "Transfer")],
            get_cursor=lambda _: 0,
            apply_event=lambda *_: True,
            batch_limit=limit,
        )


@pytest.mark.parametrize("delay", [0.01, float_info.max])
def test_projector_uses_valid_explicit_settings_over_watcher_defaults(delay):
    client = XianAsync("http://node")
    projector = EventProjector(
        client=client,
        event_sources=[EventSource("currency", "Transfer")],
        get_cursor=lambda _: 0,
        apply_event=lambda *_: True,
        batch_limit=1,
        poll_interval_seconds=delay,
    )
    assert (projector.batch_limit, projector.poll_interval_seconds) == (1, delay)


def test_xian_async_watch_events_uses_after_id_cursor() -> None:
    wallet = Wallet()
    client = XianAsync(
        "http://node",
        wallet=wallet,
        config=XianClientConfig(watcher=WatcherConfig(mode="poll")),
    )

    async def run_watch() -> list[IndexedEvent]:
        try:
            events: list[IndexedEvent] = []
            async for event in client.watch_events(
                "currency",
                "Transfer",
                after_id=10,
                limit=2,
                poll_interval_seconds=0.01,
            ):
                events.append(event)
                if len(events) == 2:
                    break
            return events
        finally:
            await client.close()

    with patch.object(
        client,
        "list_events",
        AsyncMock(
            return_value=[
                IndexedEvent(
                    id=11,
                    tx_hash="TX-11",
                    block_height=12,
                    tx_index=0,
                    event_index=0,
                    contract="currency",
                    event="Transfer",
                    signer="alice",
                    caller="alice",
                    data_indexed={"to": "bob"},
                    data={"amount": "5", "to": "bob"},
                    created="2026-03-23T12:00:12Z",
                    raw={},
                ),
                IndexedEvent(
                    id=12,
                    tx_hash="TX-12",
                    block_height=12,
                    tx_index=1,
                    event_index=0,
                    contract="currency",
                    event="Transfer",
                    signer="alice",
                    caller="alice",
                    data_indexed={"to": "carol"},
                    data={"amount": "7", "to": "carol"},
                    created="2026-03-23T12:00:12Z",
                    raw={},
                ),
            ]
        ),
    ) as list_events:
        events = asyncio.run(run_watch())

    assert [event.id for event in events] == [11, 12]
    first_call = list_events.await_args_list[0]
    assert first_call.kwargs["after_id"] == 10
    assert first_call.kwargs["limit"] == 2


def test_xian_async_watch_events_uses_node_websocket_for_live_tail() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        watcher=WatcherConfig(
            mode="auto",
            poll_interval_seconds=0.01,
            batch_limit=25,
            websocket_url="http://rpc.example:26657",
        )
    )
    websocket = _FakeWebSocket(
        [
            {"jsonrpc": "2.0", "id": "xian-py-watch-events", "result": {}},
            _ws_tx_payload(
                {
                    "hash": "EXECUTION-TX-12",
                    "events": [
                        {
                            "contract": "currency",
                            "event": "Transfer",
                            "signer": "alice",
                            "caller": "alice",
                            "data_indexed": {"to": "carol"},
                            "data": {"amount": "7", "to": "carol"},
                        }
                    ],
                },
                index=1,
                tx_hash="TX-12",
            ),
        ]
    )
    session = _FakeWebSocketSession(websocket=websocket)
    client = XianAsync(
        "http://node",
        wallet=wallet,
        config=config,
        session=session,
    )

    async def run_watch() -> list[IndexedEvent]:
        try:
            events: list[IndexedEvent] = []
            async for event in client.watch_events(
                "currency",
                "Transfer",
                after_id=10,
            ):
                events.append(event)
                if len(events) == 2:
                    break
            return events
        finally:
            await client.close()

    first = IndexedEvent.from_dict({"id": 11, "tx_hash": "TX-11"})
    second = IndexedEvent.from_dict({"id": 12, "tx_hash": "TX-12"})
    with patch.object(client, "list_events", AsyncMock(side_effect=[[first], [], [second]])):
        events = asyncio.run(run_watch())

    assert [event.id for event in events] == [11, 12]
    assert session.ws_connect_calls[0][0] == "ws://rpc.example:26657/websocket"
    assert websocket.sent[0] == {
        "jsonrpc": "2.0",
        "method": "subscribe",
        "id": "xian-py-watch-events",
        "params": {"query": "xian.event='Tx' AND Transfer.contract='currency'"},
    }


@pytest.mark.parametrize("live_hint", [False, True])
def test_indexed_watcher_replays_after_bds_catches_up(live_hint: bool) -> None:
    class OpenWebSocket(_FakeWebSocket):
        async def receive(self):
            if not self.payloads:
                await asyncio.Event().wait()
            return await super().receive()

    payloads = [{"jsonrpc": "2.0", "id": "xian-py-watch-events", "result": {}}]
    if live_hint:
        payloads.append(
            _ws_tx_payload(
                {"hash": "TX-12", "events": [{"contract": "currency", "event": "Transfer"}]},
                index=1,
                tx_hash="TX-12",
            )
        )
    later_event = IndexedEvent.from_dict({"id": 12, "tx_hash": "TX-12", "event_index": 0})
    earlier_event = IndexedEvent.from_dict({"id": 11, "tx_hash": "TX-11", "event_index": 0})
    session = _FakeWebSocketSession(websocket=OpenWebSocket(payloads))
    client = XianAsync(
        "http://node",
        config=XianClientConfig(
            watcher=WatcherConfig(mode="websocket", poll_interval_seconds=0.01)
        ),
        session=session,
    )

    async def replay():
        iterator = client.watch_events("currency", "Transfer", after_id=10)
        try:
            async with asyncio.timeout(1):
                assert await anext(iterator) == earlier_event
                assert await anext(iterator) == later_event
        finally:
            await iterator.aclose()
            await client.close()

    with (
        patch.object(
            client, "list_events", AsyncMock(side_effect=[[], [earlier_event, later_event]])
        ) as list_events,
        patch.object(client, "get_events_for_tx", AsyncMock(return_value=[later_event])),
    ):
        asyncio.run(replay())
    assert [call.kwargs["after_id"] for call in list_events.await_args_list] == [10, 10]
    assert len(session.ws_connect_calls) == 1


def test_xian_async_watch_events_auto_falls_back_to_polling() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        watcher=WatcherConfig(
            mode="auto",
            poll_interval_seconds=0.01,
            batch_limit=25,
            websocket_url="http://rpc.example:26657",
        )
    )
    session = _FakeWebSocketSession(connect_error=OSError("offline"))
    client = XianAsync(
        "http://node",
        wallet=wallet,
        config=config,
        session=session,
    )

    async def run_watch() -> IndexedEvent:
        try:
            async for event in client.watch_events(
                "currency",
                "Transfer",
                after_id=10,
            ):
                return event
        finally:
            await client.close()

    with patch.object(
        client,
        "list_events",
        AsyncMock(
            return_value=[
                IndexedEvent(
                    id=11,
                    tx_hash="TX-11",
                    block_height=12,
                    tx_index=0,
                    event_index=0,
                    contract="currency",
                    event="Transfer",
                    signer="alice",
                    caller="alice",
                    data_indexed={"to": "bob"},
                    data={"amount": "5", "to": "bob"},
                    created="2026-03-23T12:00:12Z",
                    raw={},
                )
            ]
        ),
    ):
        event = asyncio.run(run_watch())

    assert event.id == 11
    assert session.ws_connect_calls[0][0] == "ws://rpc.example:26657/websocket"


def test_indexed_watcher_keeps_polling_after_websocket_disconnect() -> None:
    websocket = _FakeWebSocket([{"id": "xian-py-watch-events", "result": {}}])

    class DroppedWebSocketSession(_FakeWebSocketSession):
        def ws_connect(self, url: str, **kwargs):
            if self.ws_connect_calls:
                self.connect_error = OSError("websocket unavailable")
            return super().ws_connect(url, **kwargs)

    client = XianAsync(
        "http://node",
        config=XianClientConfig(watcher=WatcherConfig(mode="auto", poll_interval_seconds=0.01)),
        session=DroppedWebSocketSession(websocket=websocket),
    )
    first = IndexedEvent.from_dict({"id": 11, "tx_hash": "TX-11"})
    second = IndexedEvent.from_dict({"id": 12, "tx_hash": "TX-12"})

    async def watch() -> None:
        async with client:
            iterator = client.watch_events("currency", "Transfer", after_id=10)
            try:
                async with asyncio.timeout(1):
                    assert await anext(iterator) == first
                    assert await anext(iterator) == second
            finally:
                await iterator.aclose()

    with patch.object(
        client, "list_events", AsyncMock(side_effect=[[first], [], [second]])
    ) as read:
        asyncio.run(watch())
    assert [call.kwargs["after_id"] for call in read.await_args_list] == [10, 11, 11]


def test_xian_async_watch_live_events_uses_node_websocket_without_bds() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        watcher=WatcherConfig(
            mode="poll",
            poll_interval_seconds=0.01,
            websocket_url="http://rpc.example:26657",
        )
    )
    websocket = _FakeWebSocket(
        [
            {"jsonrpc": "2.0", "id": "xian-py-watch-events", "result": {}},
            _ws_tx_payload(
                {
                    "hash": "EXECUTION-TX-12",
                    "events": [
                        {
                            "contract": "currency",
                            "event": "Transfer",
                            "signer": "alice",
                            "caller": "alice",
                            "data_indexed": {"to": "carol"},
                            "data": {"amount": "7", "to": "carol"},
                        }
                    ],
                },
                index=1,
                tx_hash="TX-12",
            ),
        ]
    )
    session = _FakeWebSocketSession(websocket=websocket)
    client = XianAsync(
        "http://node",
        wallet=wallet,
        config=config,
        session=session,
    )

    async def run_watch() -> LiveEvent:
        try:
            async for event in client.watch_live_events(
                "currency",
                "Transfer",
            ):
                return event
        finally:
            await client.close()

    with (
        patch.object(
            client,
            "list_events",
            AsyncMock(side_effect=AssertionError("list_events not expected")),
        ),
        patch.object(
            client,
            "get_events_for_tx",
            AsyncMock(side_effect=AssertionError("get_events_for_tx not expected")),
        ),
    ):
        event = asyncio.run(run_watch())

    assert event.tx_hash == "TX-12"
    assert event.block_height == 12
    assert event.tx_index == 1
    assert event.event_index == 0
    assert event.contract == "currency"
    assert event.event == "Transfer"
    assert event.signer == "alice"
    assert event.caller == "alice"
    assert event.data_indexed == {"to": "carol"}
    assert event.data == {"amount": "7", "to": "carol"}
    assert session.ws_connect_calls[0][0] == "ws://rpc.example:26657/websocket"


def test_sync_watch_events_wraps_async_iterator() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-testnet", wallet=wallet)

    async def async_events():
        yield IndexedEvent(
            id=21,
            tx_hash="TX-21",
            block_height=21,
            tx_index=0,
            event_index=0,
            contract="currency",
            event="Transfer",
            signer="alice",
            caller="alice",
            data_indexed={"to": "bob"},
            data={"amount": "2", "to": "bob"},
            created="2026-03-23T12:00:21Z",
            raw={},
        )
        yield IndexedEvent(
            id=22,
            tx_hash="TX-22",
            block_height=22,
            tx_index=0,
            event_index=0,
            contract="currency",
            event="Transfer",
            signer="alice",
            caller="alice",
            data_indexed={"to": "carol"},
            data={"amount": "3", "to": "carol"},
            created="2026-03-23T12:00:22Z",
            raw={},
        )

    try:
        with patch.object(client._async_client, "watch_events", return_value=async_events()):
            iterator = client.watch_events("currency", "Transfer", after_id=20)
            first = next(iterator)
            second = next(iterator)
            iterator.close()
    finally:
        client.close()

    assert first.id == 21
    assert second.id == 22


def test_sync_watch_live_events_wraps_async_iterator() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-testnet", wallet=wallet)

    async def async_events():
        yield LiveEvent(
            tx_hash="TX-21",
            block_height=21,
            tx_index=0,
            event_index=0,
            contract="currency",
            event="Transfer",
            signer="alice",
            caller="alice",
            data_indexed={"to": "bob"},
            data={"amount": "2", "to": "bob"},
            raw={},
        )
        yield LiveEvent(
            tx_hash="TX-22",
            block_height=22,
            tx_index=0,
            event_index=0,
            contract="currency",
            event="Transfer",
            signer="alice",
            caller="alice",
            data_indexed={"to": "carol"},
            data={"amount": "3", "to": "carol"},
            raw={},
        )

    try:
        with patch.object(
            client._async_client,
            "watch_live_events",
            return_value=async_events(),
        ):
            iterator = client.watch_live_events("currency", "Transfer")
            first = next(iterator)
            second = next(iterator)
            iterator.close()
    finally:
        client.close()

    assert first.tx_hash == "TX-21"
    assert second.tx_hash == "TX-22"


def test_xian_async_get_node_status_retries_transport_errors() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        retry=RetryPolicy(
            max_attempts=2,
            initial_delay_seconds=0.0,
            max_delay_seconds=0.0,
        )
    )
    client = XianAsync("http://node", wallet=wallet, config=config)

    async def run_status() -> NodeStatus:
        try:
            return await client.get_node_status()
        finally:
            await client.close()

    payload = {
        "result": {
            "node_info": {
                "id": "NODE-1",
                "moniker": "validator-1",
                "network": "xian-testnet",
            },
            "sync_info": {
                "latest_block_height": "12",
                "latest_block_hash": "BLOCK-12",
                "latest_app_hash": "APP-12",
                "latest_block_time": "2026-03-23T12:00:00Z",
                "catching_up": False,
            },
        }
    }

    with patch.object(
        tr,
        "request_json_async",
        AsyncMock(side_effect=[TransportError("offline"), payload]),
    ) as request_json:
        status = asyncio.run(run_status())

    assert status.latest_block_height == 12
    assert request_json.await_count == 2


def test_xian_async_reserve_nonce_retries_transport_errors() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        retry=RetryPolicy(
            max_attempts=2,
            initial_delay_seconds=0.0,
            max_delay_seconds=0.0,
        )
    )
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=wallet,
        config=config,
    )

    async def run_reserve() -> int:
        try:
            return await client._reserve_nonce(None)
        finally:
            await client.close()

    with patch.object(
        tr,
        "get_nonce_async",
        AsyncMock(side_effect=[TransportError("offline"), 11]),
    ) as get_nonce_async:
        nonce = asyncio.run(run_reserve())

    assert nonce == 11
    assert get_nonce_async.await_count == 2


def test_xian_async_simulate_retries_transport_errors() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        retry=RetryPolicy(
            max_attempts=2,
            initial_delay_seconds=0.0,
            max_delay_seconds=0.0,
        )
    )
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=wallet,
        config=config,
    )

    payload = {"status": 0, "result": "ok"}

    async def run_simulate() -> dict:
        try:
            return await client.simulate("currency", "balance_of", {"address": wallet.public_key})
        finally:
            await client.close()

    with patch.object(
        tr,
        "simulate_tx_async",
        AsyncMock(side_effect=[TransportError("offline"), payload]),
    ) as simulate_tx_async:
        result = asyncio.run(run_simulate())

    assert result == payload
    assert simulate_tx_async.await_count == 2


def test_xian_async_wait_for_tx_retries_transport_errors() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        retry=RetryPolicy(
            max_attempts=2,
            initial_delay_seconds=0.0,
            max_delay_seconds=0.0,
        )
    )
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=wallet,
        config=config,
    )

    payload = {
        "result": {
            "tx": {
                "payload": {
                    "contract": "currency",
                    "function": "transfer",
                }
            },
            "tx_result": {
                "code": 0,
                "data": {"status": 0, "result": "ok"},
            },
        }
    }

    async def run_wait() -> TransactionReceipt:
        try:
            return await client.wait_for_tx(
                "abc123",
                timeout_seconds=1.0,
                poll_interval_seconds=0.0,
            )
        finally:
            await client.close()

    with patch.object(
        tr,
        "wait_for_tx_async",
        AsyncMock(side_effect=[TransportError("offline"), payload]),
    ) as wait_for_tx_async:
        receipt = asyncio.run(run_wait())

    assert receipt.success is True
    assert receipt.transaction["payload"]["function"] == "transfer"
    assert wait_for_tx_async.await_count == 2


def test_xian_async_retry_callback_reports_read_retries() -> None:
    wallet = Wallet()
    events: list[RetryEvent] = []
    config = XianClientConfig(
        retry=RetryPolicy(
            max_attempts=2,
            initial_delay_seconds=0.125,
            max_delay_seconds=1.0,
            on_retry=events.append,
        )
    )
    client = XianAsync("http://node", wallet=wallet, config=config)

    async def run_status() -> NodeStatus:
        try:
            return await client.get_node_status()
        finally:
            await client.close()

    payload = {
        "result": {
            "node_info": {
                "id": "NODE-1",
                "moniker": "validator-1",
                "network": "xian-testnet",
            },
            "sync_info": {
                "latest_block_height": "12",
                "latest_block_hash": "BLOCK-12",
                "latest_app_hash": "APP-12",
                "latest_block_time": "2026-03-23T12:00:00Z",
                "catching_up": False,
            },
        }
    }

    with patch.object(
        tr,
        "request_json_async",
        AsyncMock(side_effect=[TransportError("offline"), payload]),
    ):
        asyncio.run(run_status())

    assert len(events) == 1
    assert events[0].operation == "read"
    assert events[0].attempt == 1
    assert events[0].max_attempts == 2
    assert events[0].next_delay_seconds == pytest.approx(0.125)
    assert isinstance(events[0].error, TransportError)


def test_xian_async_retry_callback_reports_broadcast_retries() -> None:
    wallet = Wallet()
    events: list[RetryEvent] = []
    config = XianClientConfig(
        retry=RetryPolicy(
            max_attempts=2,
            initial_delay_seconds=0.25,
            max_delay_seconds=1.0,
            on_retry=events.append,
        ),
        submission=SubmissionConfig(mode="async"),
    )
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=wallet,
        config=config,
    )

    async def run_send() -> TransactionSubmission:
        try:
            return await client.send_tx(
                contract="currency",
                function="transfer",
                kwargs={"to": "bob", "amount": 1},
                nonce=7,
                chi=25,
                mode="async",
                wait_for_tx=False,
            )
        finally:
            await client.close()

    payload = {"result": {"hash": "ABC123", "code": 0}}
    with patch.object(
        tr,
        "broadcast_tx_nowait_async",
        AsyncMock(side_effect=[TransportError("offline"), payload]),
    ):
        receipt = asyncio.run(run_send())

    assert receipt.submitted is True
    assert len(events) == 1
    assert events[0].operation == "broadcast"
    assert events[0].attempt == 1
    assert events[0].max_attempts == 2
    assert events[0].next_delay_seconds == pytest.approx(0.25)
    assert isinstance(events[0].error, TransportError)


def test_xian_async_send_tx_uses_submission_defaults_from_config() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        submission=SubmissionConfig(
            mode="async",
            wait_for_tx=True,
            timeout_seconds=1.0,
            poll_interval_seconds=0.0,
        )
    )
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=wallet,
        config=config,
    )

    async def run_send() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1, "to": wallet.public_key},
            )
        finally:
            await client.close()

    with patch.object(tr, "get_nonce_async", AsyncMock(return_value=11)):
        with patch.object(
            tr,
            "simulate_tx_async",
            AsyncMock(return_value={"chi_used": 80}),
        ):
            with patch.object(
                tr,
                "create_tx",
                return_value={"signed": True},
            ) as create_tx:
                with patch.object(
                    tr,
                    "broadcast_tx_nowait_async",
                    AsyncMock(return_value={"result": {"hash": "abc123"}}),
                ):
                    with patch.object(
                        tr,
                        "get_tx_async",
                        AsyncMock(
                            return_value={
                                "result": {
                                    "tx": {"payload": {"contract": "currency"}},
                                    "tx_result": {
                                        "code": 0,
                                        "data": {"result": "ok"},
                                    },
                                }
                            }
                        ),
                    ):
                        result = asyncio.run(run_send())

    create_payload = create_tx.call_args.args[0]
    assert create_payload["chi_supplied"] == 82
    assert result.submitted is True
    assert result.finalized is True
    assert result.receipt is not None


def test_xian_async_watch_events_uses_watcher_defaults_from_config() -> None:
    wallet = Wallet()
    config = XianClientConfig(
        watcher=WatcherConfig(
            mode="poll",
            poll_interval_seconds=0.01,
            batch_limit=25,
        )
    )
    client = XianAsync("http://node", wallet=wallet, config=config)

    async def run_watch() -> IndexedEvent:
        try:
            async for event in client.watch_events(
                "currency",
                "Transfer",
                after_id=10,
            ):
                return event
        finally:
            await client.close()

    with patch.object(
        client,
        "list_events",
        AsyncMock(
            return_value=[
                IndexedEvent(
                    id=11,
                    tx_hash="TX-11",
                    block_height=12,
                    tx_index=0,
                    event_index=0,
                    contract="currency",
                    event="Transfer",
                    signer="alice",
                    caller="alice",
                    data_indexed={"to": "bob"},
                    data={"amount": "5", "to": "bob"},
                    created="2026-03-23T12:00:12Z",
                    raw={},
                )
            ]
        ),
    ) as list_events:
        event = asyncio.run(run_watch())

    assert event.id == 11
    first_call = list_events.await_args_list[0]
    assert first_call.kwargs["after_id"] == 10
    assert first_call.kwargs["limit"] == 25


def test_async_contract_client_send_merges_kwargs() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    contract = client.contract("currency")
    client.send_tx = AsyncMock(
        return_value=TransactionSubmission.from_dict(
            {
                "submitted": True,
                "admission": "accepted",
                "finalized": False,
                "tx_hash": "abc123",
                "mode": "checktx",
                "nonce": 1,
                "chi_supplied": 100,
                "chi_estimated": 90,
                "message": None,
                "response": {},
                "receipt": None,
            }
        )
    )

    result = asyncio.run(
        contract.send(
            "transfer",
            kwargs={"amount": 1},
            to="bob",
            mode="checktx",
        )
    )

    assert result.tx_hash == "abc123"
    client.send_tx.assert_awaited_once_with(
        contract="currency",
        function="transfer",
        kwargs={"amount": 1, "to": "bob"},
        chi=None,
        nonce=None,
        chain_id=None,
        mode="checktx",
        wait_for_tx=None,
        timeout_seconds=None,
        poll_interval_seconds=None,
    )


def test_async_token_client_uses_token_helpers() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    token = client.token("currency")
    client.get_balance = AsyncMock(return_value=ContractingDecimal("12.5"))
    client.send = AsyncMock(
        return_value=TransactionSubmission.from_dict(
            {
                "submitted": True,
                "admission": "accepted",
                "finalized": False,
                "tx_hash": "tx-transfer",
                "mode": "checktx",
                "nonce": 1,
                "chi_supplied": 100,
                "chi_estimated": 90,
                "message": None,
                "response": {},
                "receipt": None,
            }
        )
    )
    client.get_state = AsyncMock(return_value=ContractingDecimal("7.0"))

    balance = asyncio.run(token.balance_of())
    transfer = asyncio.run(token.transfer("bob", 5, mode="checktx"))
    allowance = asyncio.run(token.allowance("con_dex"))

    assert balance == ContractingDecimal("12.5")
    assert transfer.tx_hash == "tx-transfer"
    assert allowance == ContractingDecimal("7.0")
    client.get_balance.assert_awaited_once_with(
        address=None,
        contract="currency",
    )
    client.send.assert_awaited_once_with(
        amount=5,
        to_address="bob",
        token="currency",
        chi=None,
        mode="checktx",
        wait_for_tx=None,
        timeout_seconds=None,
        poll_interval_seconds=None,
    )


def test_token_client_allowance_reads_approvals() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-local-1", wallet=wallet)
    client.get_state = MagicMock(return_value=ContractingDecimal("7.0"))

    allowance = client.token("currency").allowance("con_dex")

    assert allowance == ContractingDecimal("7.0")
    assert client.get_state.call_args.args == (
        "currency",
        "approvals",
        wallet.public_key,
        "con_dex",
    )


def test_async_state_key_client_uses_exact_full_key() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    state_key = client.state_key("currency", "balances", "alice")
    client.get_state = AsyncMock(return_value=10)
    client.get_state_history = AsyncMock(return_value=[])

    value = asyncio.run(state_key.get())
    history = asyncio.run(state_key.history(limit=5, offset=2))

    assert value == 10
    assert history == []
    assert state_key.full_key == "currency.balances:alice"
    client.get_state.assert_awaited_once_with("currency", "balances", "alice")
    client.get_state_history.assert_awaited_once_with(
        "currency.balances:alice",
        limit=5,
        offset=2,
    )


def test_async_state_key_client_stringifies_non_string_keys() -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)
    state_key = client.state_key("con_pairs", "pairs", 1, "reserve0")
    client.get_state = AsyncMock(return_value=500)
    client.get_state_history = AsyncMock(return_value=[])

    value = asyncio.run(state_key.get())
    history = asyncio.run(state_key.history(limit=2))

    assert value == 500
    assert history == []
    assert state_key.full_key == "con_pairs.pairs:1:reserve0"
    client.get_state.assert_awaited_once_with("con_pairs", "pairs", 1, "reserve0")
    client.get_state_history.assert_awaited_once_with(
        "con_pairs.pairs:1:reserve0",
        limit=2,
        offset=0,
    )


def test_sync_contract_and_event_helpers_delegate_to_root_client() -> None:
    wallet = Wallet()
    client = Xian("http://node", chain_id="xian-local-1", wallet=wallet)
    contract = client.contract("ledger")
    events = client.events("currency", "Transfer")
    state_key = client.state_key("currency", "balances", "alice")
    client.send_tx = lambda **kwargs: kwargs
    client.list_events = lambda contract, event, **kwargs: [
        {"contract": contract, "event": event, **kwargs}
    ]
    client.get_state = lambda contract, variable, *keys: (
        contract,
        variable,
        keys,
    )
    client.get_state_history = lambda key, **kwargs: [{"key": key, **kwargs}]

    try:
        send_payload = contract.send("set_value", value=3)
        event_payload = events.list(after_id=10, limit=5)
        state_value = state_key.get()
        state_history = state_key.history(limit=2)
    finally:
        client.close()

    assert send_payload["contract"] == "ledger"
    assert send_payload["function"] == "set_value"
    assert send_payload["kwargs"] == {"value": 3}
    assert event_payload[0]["after_id"] == 10
    assert event_payload[0]["limit"] == 5
    assert state_value == ("currency", "balances", ("alice",))
    assert state_history[0]["key"] == "currency.balances:alice"


@pytest.mark.parametrize("nested", [False, True])
def test_v1_get_state_preserves_versioned_set_member_types(nested):
    from decimal import Decimal

    from xian_runtime_types.collections import ContractingFrozenSet, ContractingSet

    wire = {
        "__set__": {
            "codec": "xian-set-1",
            "items": [
                ["tuple", [["str", "decimal"], ["raw_decimal", 0, "1234567890123456789", -18]]],
                ["tuple", [["str", "large"], ["int", "9007199254740993"]]],
                ["tuple", [["str", "negative-zero"], ["float", "8000000000000000"]]],
                ["frozenset", [["bytes", "00ff"]]],
            ],
        },
    }
    payload = {"stored": wire} if nested else wire
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=Wallet(),
        config=XianClientConfig(vm_profile="xian_vm_v1"),
    )
    client._session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {"result": {"response": {"value": _b64(json.dumps(payload)), "info": "dict"}}},
            ),
        ],
    )
    result = asyncio.run(client.get_state("con_demo", "state"))
    value = result["stored"] if nested else result
    assert isinstance(value, ContractingSet)
    pairs = dict(member for member in value if isinstance(member, tuple))
    assert pairs["large"] == 9007199254740993
    assert isinstance(pairs["large"], int)
    assert pairs["negative-zero"].hex() == "-0x0.0p+0"
    assert isinstance(pairs["decimal"], Decimal)
    assert pairs["decimal"] == Decimal("1.234567890123456789")
    frozen = next(member for member in value if isinstance(member, ContractingFrozenSet))
    assert list(frozen) == [b"\x00\xff"]


@pytest.mark.parametrize(
    ("mode", "broadcaster", "response"),
    [
        (
            "checktx",
            "broadcast_tx_wait_async",
            {"result": {"code": 1, "codespace": "mempool", "log": "tx already exists in mempool"}},
        ),
        (
            "commit",
            "broadcast_tx_commit_async",
            {
                "result": {
                    "check_tx": {
                        "code": 1,
                        "codespace": "mempool",
                        "log": "tx already exists in mempool",
                    },
                    "height": "0",
                }
            },
        ),
    ],
)
def test_xian_async_duplicate_tx_quarantines_the_automatic_nonce(
    mode, broadcaster, response
) -> None:
    from xian_py.exception import NonceReservationError

    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    async def run() -> TransactionSubmission:
        try:
            first = await client.send_tx(
                "currency", "transfer", {"amount": 1, "to": wallet.public_key}, chi=100, mode=mode
            )
            with pytest.raises(NonceReservationError):
                await client.send_tx(
                    "currency",
                    "transfer",
                    {"amount": 1, "to": wallet.public_key},
                    chi=100,
                    mode=mode,
                )
            return first
        finally:
            await client.close()

    with patch.object(tr, "get_nonce_async", AsyncMock(return_value=11)):
        with patch.object(tr, broadcaster, AsyncMock(return_value=response)):
            result = asyncio.run(run())

    assert result.submitted and not result.finalized
    assert result.admission == "unknown"
    assert result.tx_hash is not None
    assert "already exists" in result.message


@pytest.mark.parametrize(
    ("response", "admission", "finalized", "message"),
    [
        (
            {"check_tx": {"code": 0}, "tx_result": {"code": 0}, "height": "5"},
            "accepted",
            True,
            None,
        ),
        (
            {"check_tx": {"code": 0}, "tx_result": {"code": 3, "log": "boom"}, "height": "5"},
            "accepted",
            True,
            "boom",
        ),
        (
            {"tx_result": {"code": 3, "log": "boom"}, "height": "5"},
            "unknown",
            True,
            "boom",
        ),
        (
            {"check_tx": {"code": "0"}, "tx_result": {"code": 0}, "height": "5"},
            "unknown",
            True,
            None,
        ),
        (
            {"check_tx": 7, "tx_result": {"code": 0}, "height": "5"},
            "unknown",
            True,
            None,
        ),
        (
            {"check_tx": {"code": 7}, "tx_result": {"code": 0}, "height": "5"},
            "rejected",
            True,
            None,
        ),
        (
            {"check_tx": {"code": 0}, "tx_result": {"code": 0}},
            "accepted",
            False,
            "Transaction was not finalized",
        ),
        (
            {"check_tx": {"code": 0}, "tx_result": {"log": "no result code"}, "height": "5"},
            "accepted",
            False,
            "no result code",
        ),
        (
            {"check_tx": {"code": 0}, "tx_result": {"code": 0}, "height": "invalid"},
            "accepted",
            False,
            "Transaction was not finalized",
        ),
        (
            {"check_tx": {"code": 0}, "tx_result": {"code": False}, "height": "5"},
            "accepted",
            False,
            "Transaction was not finalized",
        ),
        ({"check_tx": {"code": 7, "log": "bad nonce"}}, "rejected", False, "bad nonce"),
        ({}, "unknown", False, "CheckTx outcome unavailable"),
    ],
)
def test_xian_async_commit_outcomes(response, admission, finalized, message) -> None:
    wallet = Wallet()
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=wallet)

    async def run() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency",
                "transfer",
                {"amount": 1},
                chi=100,
                nonce=3,
                mode="commit",
                wait_for_tx=True,
            )
        finally:
            await client.close()

    data = {"result": {"hash": "hash", **response}}
    with patch.object(tr, "broadcast_tx_commit_async", AsyncMock(return_value=data)):
        with patch.object(client, "wait_for_tx", AsyncMock()) as wait_for_tx:
            result = asyncio.run(run())

    wait_for_tx.assert_not_awaited()
    assert (result.submitted, result.admission, result.finalized) == (True, admission, finalized)
    assert result.message == message
    assert result.response == data
    if finalized:
        assert result.receipt is not None
        assert result.receipt.success is (message is None)
        assert result.receipt.tx_hash == "hash"
        assert result.receipt.transaction["payload"]["function"] == "transfer"
    else:
        assert result.receipt is None


def test_xian_async_commit_receipt_decodes_execution_data() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())
    execution = {"status": 1, "result": "contract rejected", "chi_used": 42}
    data = {
        "result": {
            "check_tx": {"code": 0},
            "hash": "hash",
            "height": "5",
            "tx_result": {"code": 1, "data": _b64(json.dumps(execution))},
        }
    }

    async def run() -> TransactionSubmission:
        async with client:
            return await client.send_tx(
                "currency", "transfer", {"amount": 1}, chi=100, nonce=3, mode="commit"
            )

    with patch.object(tr, "broadcast_tx_commit_async", AsyncMock(return_value=data)):
        result = asyncio.run(run())

    assert result.finalized
    assert result.admission == "accepted"
    assert result.receipt is not None
    assert not result.receipt.success
    assert result.receipt.execution == execution
    assert result.receipt.chi_used == 42


def _send_checktx(client: XianAsync, broadcast: AsyncMock, **kwargs) -> TransactionSubmission:
    async def run() -> TransactionSubmission:
        try:
            return await client.send_tx(
                "currency", "transfer", {"amount": 1, "to": "bob"}, chi=100, **kwargs
            )
        finally:
            await client.close()

    with patch.object(tr, "get_nonce_async", AsyncMock(return_value=11)):
        with patch.object(tr, "broadcast_tx_wait_async", broadcast):
            return asyncio.run(run())


@pytest.mark.parametrize(
    ("response", "submitted", "admission", "message"),
    [
        ({"code": 0}, True, "accepted", None),
        ({"code": 5, "log": "insufficient chi"}, True, "rejected", "insufficient chi"),
        ({"code": 0xFFFF_FFFF}, True, "rejected", "CheckTx failed"),
        ({"code": "0"}, True, "unknown", "CheckTx outcome unavailable"),
        ({"code": True}, True, "unknown", "CheckTx outcome unavailable"),
        ({"code": 1.5}, True, "unknown", "CheckTx outcome unavailable"),
        ({"code": -1}, True, "unknown", "CheckTx outcome unavailable"),
        ({"code": 0x1_0000_0000}, True, "unknown", "CheckTx outcome unavailable"),
        ({}, True, "unknown", "CheckTx outcome unavailable"),
        ({"code": 1, "codespace": "mempool"}, False, "unknown", None),
        (
            {"code": 1, "codespace": "xian", "log": "tx already exists in mempool"},
            True,
            "rejected",
            "tx already exists in mempool",
        ),
    ],
)
def test_xian_async_send_tx_checktx_mode_reports_admission_and_rejection_log(
    response, submitted, admission, message
) -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    result = _send_checktx(
        client,
        AsyncMock(return_value={"result": {"hash": "abc123", **response}}),
        mode="checktx",
        wait_for_tx=False,
    )

    assert (result.submitted, result.admission, result.finalized) == (submitted, admission, False)
    assert result.tx_hash == "abc123"
    assert result.message == message


@pytest.mark.parametrize(
    ("error", "message"),
    [
        ({"code": -32603, "message": "Internal error", "data": "tx too large"}, "tx too large"),
        ({"code": -32603, "message": "Internal error"}, "Internal error"),
    ],
)
def test_xian_async_send_tx_reports_rpc_error_without_waiting_for_a_receipt(error, message) -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())

    with patch.object(client, "wait_for_tx", AsyncMock()) as wait_for_tx:
        result = _send_checktx(
            client, AsyncMock(return_value={"error": error}), mode="checktx", wait_for_tx=True
        )

    wait_for_tx.assert_not_awaited()
    assert not result.submitted and not result.finalized
    assert result.admission == "unknown"
    assert result.tx_hash is None
    assert result.message == message


def test_xian_async_send_tx_raises_broadcast_error_when_local_hash_recovery_fails() -> None:
    client = XianAsync(
        "http://node",
        chain_id="xian-local-1",
        wallet=Wallet(),
        config=XianClientConfig(retry=RetryPolicy(max_attempts=1)),
    )
    lost = TransportError("Timeout on reading data from socket")
    not_found = TxTimeoutError("transaction not found")

    with patch.object(client, "wait_for_tx", AsyncMock(side_effect=not_found)):
        with pytest.raises(TransportError) as raised:
            _send_checktx(client, AsyncMock(side_effect=lost), wait_for_tx=True)

    assert raised.value is lost
    assert raised.value.__cause__ is not_found


def test_xian_async_send_tx_rejects_unknown_broadcast_mode() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())
    broadcast = AsyncMock()

    with pytest.raises(ValueError, match="mode must be one of"):
        _send_checktx(client, broadcast, mode="sync")

    broadcast.assert_not_awaited()


def test_registry_queries_distinguish_absence_from_malformed_responses():
    async def query(response):
        client = XianAsync("http://node", chain_id="local-test")
        try:
            with patch.object(
                tr, "request_json_async", AsyncMock(return_value={"result": {"response": response}})
            ):
                return await client.get_state("_accounts", "policy")
        finally:
            await client.close()

    assert asyncio.run(query({"value": "AA=="})) is None
    policy = {"version": 2, "transition_chi": 1000}
    assert asyncio.run(query({"value": _b64(json.dumps(policy)), "info": "dict"})) == policy
    for response in (
        {},
        {"value": None},
        {"value": ""},
        {"value": "invalid!"},
        {"value": _b64("null")},
        {"value": _b64("{}"), "info": "dict"},
        {"value": "AA==", "code": 1},
    ):
        with pytest.raises(AbciError):
            asyncio.run(query(response))


@pytest.mark.parametrize("recipient,index", [("alice", 0), ("bob", 1)])
def test_filtered_live_watcher_selects_one_emission_in_a_transaction(recipient, index):
    payload = _ws_tx_payload(
        {
            "events": [
                {"contract": "currency", "event": "Transfer", "data_indexed": {"to": address}}
                for address in ("alice", "bob")
            ]
        }
    )
    payload["result"]["data"]["value"]["TxResult"]["matchedEventIndexes"] = [index]
    socket = _FakeWebSocket([{"id": "xian-py-watch-events", "result": {}}, payload])
    client = XianAsync("http://node", session=_FakeWebSocketSession(websocket=socket))

    async def read():
        async with client:
            return await asyncio.wait_for(
                anext(client.token().transfers().watch_live(filters={"to": recipient})), 1
            )

    item = asyncio.run(read())
    assert item.event_index == index
    assert item.data_indexed == {"to": recipient}
    assert (
        socket.sent[0]["params"]["query"]
        == f"xian.event='Tx' AND Transfer.contract='currency' AND Transfer.to='{recipient}'"
    )


@pytest.mark.parametrize("indexes", [[0, 0], [1, 0], [0, False], [0, 2], [0, -1]])
def test_filtered_live_watcher_checks_all_indexes_before_the_first_delivery(indexes):
    payload = _ws_tx_payload(
        {
            "events": [
                {"contract": "currency", "event": "Transfer", "data_indexed": {"to": "bob"}}
                for _ in range(2)
            ]
        }
    )
    payload["result"]["data"]["value"]["TxResult"]["matchedEventIndexes"] = indexes
    socket = _FakeWebSocket([{"id": "xian-py-watch-events", "result": {}}, payload])

    async def read():
        async with XianAsync(
            "http://node", session=_FakeWebSocketSession(websocket=socket)
        ) as client:
            await asyncio.wait_for(
                anext(client.token().transfers().watch_live(filters={"to": "bob"})), 1
            )

    with pytest.raises(RpcError):
        asyncio.run(read())
    assert len(socket.sent) == 1


def test_filtered_live_rejection_does_not_retry_or_deliver_unfiltered_events():
    for reply in [
        {"error": {"message": "unsupported event query", "code": -32602}},
        _ws_tx_payload({"events": [{"contract": "currency", "event": "Transfer"}]}),
    ]:
        socket = _FakeWebSocket(
            [{"id": "xian-py-watch-events", "result": {}}, reply] if "result" in reply else [reply]
        )
        session = _FakeWebSocketSession(websocket=socket)

        async def read():
            async with XianAsync("http://node", session=session) as client:
                await asyncio.wait_for(
                    anext(client.watch_live_events("currency", "Transfer", filters={"to": "bob"})),
                    1,
                )

        with pytest.raises(RpcError):
            asyncio.run(read())
        assert len(socket.sent) == 1


def test_sync_live_filter_escapes_values_and_supports_custom_names():
    socket = _FakeWebSocket([{"error": {"code": -32602, "message": "invalid"}}])
    with Xian("http://node", chain_id="test") as client:
        client._async_client._session = _FakeWebSocketSession(websocket=socket)
        with pytest.raises(RpcError):
            next(
                client.events("demo", "New Order").watch_live(
                    filters={"contract": r"a' AND x\b", "a.b": True, "code": 42}
                )
            )
    assert socket.sent[0]["params"]["query"] == (
        "xian.event='Tx' AND 'New Order'.contract='demo'"
        r" AND 'New Order'.'contract'='a\' AND x\\b' AND 'New Order'.'a.b'='True' AND 'New Order'.code='42'"
    )


@pytest.mark.parametrize(
    "filters",
    [{"": 1}, {"a": 1, "b": 2, "c": 3, "d": 4}, {"x": None}, {"x": 1.2}, [], {"x": "x" * 33000}],
)
def test_bad_event_filters_fail_before_connect(filters):
    with Xian("http://node", chain_id="test") as client:
        with pytest.raises((TypeError, ValueError)):
            next(client.watch_live_events("currency", "Transfer", filters=filters))


@pytest.mark.parametrize(
    "items",
    [
        [{"id": 4}],
        [{"id": 5}, {"id": 5}],
        [{"id": 7}, {"id": 6}],
        [{"id": 9}],
        [{}],
        [None],
    ],
)
def test_filtered_event_page_rejects_repeated_or_out_of_range_events(items):
    async def run():
        async with XianAsync("http://node") as client:
            client._abci_query_value = AsyncMock(
                return_value={"items": items, "scanned_id": 8, "full": False}
            )
            with pytest.raises(RpcError):
                await client.event_page("currency", "Transfer", after_id=4)

    asyncio.run(run())


@pytest.mark.parametrize("limit", [True, 1.5, 0, 1001])
def test_filtered_event_page_refuses_an_unintended_scan_limit(limit):
    client = XianAsync("http://node")
    client._abci_query_value = AsyncMock(return_value={"items": [], "scanned_id": 0, "full": False})
    with pytest.raises(ValueError, match="limit"):
        asyncio.run(client.event_page("currency", "Transfer", limit=limit))
    client._abci_query_value.assert_not_awaited()


@pytest.mark.parametrize(
    "page",
    [
        {"items": [{"id": 8}, {"id": 1}, {"id": 8}], "scanned_id": 8, "full": False},
        {"items": [], "scanned_id": -1, "full": False},
        {"items": [], "scanned_id": 0, "full": True},
    ],
)
def test_filtered_event_page_checks_newest_first_scan_before_returning_payments(page):
    client = XianAsync("http://node")
    client._abci_query_value = AsyncMock(return_value=page)
    with pytest.raises(RpcError):
        asyncio.run(client.event_page("currency", "Transfer"))


def test_filtered_event_page_preserves_newest_block_order_without_a_forward_cursor():
    async def run():
        async with XianAsync("http://node") as client:
            client._abci_query_value = AsyncMock(
                side_effect=[
                    {"items": [{"id": 8}, {"id": 1}], "scanned_id": 8, "full": True},
                    {"items": [], "scanned_id": 8, "full": False},
                ]
            )
            page = await client.event_page("currency", "Transfer")
            assert [item.id for item in page.items] == [8, 1]
            last = await client.event_page("currency", "Transfer", after_id=page.scanned_id)
            assert last.scanned_id == 8 and not last.items and not last.full

    asyncio.run(run())


@pytest.mark.parametrize(
    "page",
    [
        {"items": None, "scanned_id": 5, "full": False},
        {"items": [], "scanned_id": 5},
        {"items": [], "scanned_id": "5", "full": False},
        {"items": [], "scanned_id": 4, "full": True},
        {"items": [], "scanned_id": 3, "full": False},
    ],
)
def test_filtered_event_page_rejects_bad_scan_metadata(page):
    async def run():
        async with XianAsync("http://node") as client:
            client._abci_query_value = AsyncMock(return_value=page)
            with pytest.raises(RpcError):
                await client.event_page("currency", "Transfer", after_id=4)

    asyncio.run(run())


def test_filtered_event_page_preserves_the_scan_cursor_and_never_falls_back():
    async def run():
        async with XianAsync("http://node") as client:
            client._abci_query_value = AsyncMock(
                side_effect=[
                    {"items": [{"id": 2, "block_height": 1}], "scanned_id": 3, "full": True},
                    {"items": [], "scanned_id": 5, "full": False},
                    [{"id": 8}],
                    AbciError("unsupported route"),
                ]
            )
            client._graphql_list_events = AsyncMock()
            fields = {"to": "alice/bob", "open": True}
            page = await client.event_page(
                "currency", "Transfer", filters=fields, limit=3, after_id=0
            )
            assert page.items[0].id == 2 and page.scanned_id == 3 and page.full
            path = client._abci_query_value.await_args.args[0]
            assert path.startswith("/event_page/") and path.endswith("/limit=3/after_id=0")
            assert json.loads(bytes.fromhex(path.split("/")[2])) == [
                "currency",
                "Transfer",
                {"to": "alice/bob", "open": "True"},
            ]
            page = await client.event_page("currency", "Transfer", filters=fields, after_id=3)
            assert page.items == [] and page.scanned_id == 5 and not page.full
            with pytest.raises(RpcError):
                await client.event_page("currency", "Transfer", filters=fields)
            with pytest.raises(AbciError):
                await client.event_page("currency", "Transfer", filters=fields)
            client._graphql_list_events.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("recipient", ["ab" * 31, "0x" + "ab" * 32, "AB" * 32, "", "con_missing"])
def test_send_refuses_a_recipient_nobody_can_spend_from(recipient) -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())
    client.send_tx = AsyncMock()
    client.get_contract_source = AsyncMock(return_value=None)

    with pytest.raises(ValueError, match="invalid recipient"):
        asyncio.run(client.send(1, recipient))

    client.send_tx.assert_not_awaited()


def test_send_pays_a_deployed_contract() -> None:
    client = XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet())
    client.send_tx = AsyncMock()
    client.get_contract_source = AsyncMock(return_value="x = Variable()")

    asyncio.run(client.send(1, "con_vault"))

    assert client.send_tx.await_args.args[2]["to"] == "con_vault"


def _read_balance(simulation, *, stored=None, methods=(), hashes=(), exists=True):
    """The balance read from a node that answers ``simulation`` for ``con_token.balance_of`` and
    ``stored`` for the account's ``balances`` entry."""

    def value(data, info=""):
        encoded = (
            None if data is None else _b64(data if isinstance(data, str) else json.dumps(data))
        )
        return {"result": {"response": {"code": 0, "value": encoded, "info": info}}}

    async def query(_node_url, path, **_options):
        if path.startswith("/simulate_tx/"):
            if isinstance(simulation, Exception):
                raise simulation
            return value(simulation)
        if path.startswith("/get/con_token.balances:"):
            if isinstance(stored, Exception):
                raise stored
            return value(stored, "int")
        if path == "/contract_methods/con_token":
            named = [{"name": name, "arguments": []} for name in methods]
            return value({"methods": named} if exists else None, "dict")
        assert path == "/contract_vars/con_token", path
        return value({"variables": [], "hashes": list(hashes)} if exists else None, "dict")

    async def read():
        async with XianAsync("http://node", chain_id="xian-local-1", wallet=Wallet()) as client:
            return await client.get_balance("alice", contract="con_token")

    delays = patch.object(tr, "_FULL_NODE_DELAYS_SECONDS", ())
    with delays, patch.object(tr, "abci_query_async", query):
        return asyncio.run(read())


_NO_FUNCTION = {"status": 1, "result": "function missing"}
_NODE_IS_FULL = {"status": 1, "result": "Simulation capacity exceeded on this node; retry later"}


# The same table is in xian-js, packages/client/tests/balance.test.ts.
@pytest.mark.parametrize(
    ("node", "expected"),
    [
        ({"simulation": {"status": 0, "result": 42}}, 42),
        ({"simulation": {"status": 0, "result": None}}, 0),
        ({"simulation": _NO_FUNCTION, "stored": "7", "hashes": ["balances"]}, 7),
        ({"simulation": _NO_FUNCTION, "methods": ["transfer"], "hashes": ["balances"]}, 0),
        ({"simulation": _NODE_IS_FULL, "stored": "7", "methods": ["balance_of"]}, 7),
    ],
    ids=["computed", "no-entry", "stored", "stored-no-entry", "full-node-with-entry"],
)
def test_get_balance_of_a_token(node, expected) -> None:
    assert _read_balance(**node) == expected


@pytest.mark.parametrize(
    "node", [{"exists": False}, {"methods": ["ping"]}], ids=["missing", "no-balances"]
)
def test_get_balance_names_a_token_that_does_not_exist(node) -> None:
    with pytest.raises(TokenNotFoundError, match="'con_token' has no balance for alice"):
        _read_balance(_NO_FUNCTION, **node)


@pytest.mark.parametrize(
    ("node", "error", "text"),
    [
        ({"simulation": _NODE_IS_FULL, "methods": ["balance_of"]}, SimulationError, "retry later"),
        (
            {"simulation": TransportError("busy"), "methods": ["balance_of"]},
            TransportError,
            "busy",
        ),
        (
            {"simulation": TransportError("busy"), "stored": TransportError("down")},
            TransportError,
            "down",
        ),
        (
            {"simulation": {"status": 1, "result": "closed"}, "methods": ["balance_of"]},
            SimulationError,
            "closed",
        ),
    ],
    ids=["full-node", "simulation-unreachable", "node-unreachable", "contract-refuses"],
)
def test_get_balance_reports_why_it_could_not_read(node, error, text) -> None:
    with pytest.raises(error, match=text) as caught:
        _read_balance(**node)
    assert not isinstance(caught.value, TokenNotFoundError)


def test_get_balance_refuses_a_value_that_is_not_a_number() -> None:
    with pytest.raises(XianException, match="Unsupported balance type"):
        _read_balance({"status": 0, "result": ["7"]}, methods=["balance_of"])
