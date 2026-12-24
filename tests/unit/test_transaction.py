import asyncio
import base64
import hashlib
import json
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from _http_fakes import FakeJsonBody
from xian_runtime_types.decimal import ContractingDecimal

from xian_py.exception import (
    AbciError,
    RpcError,
    TransactionError,
    TransportError,
    TxTimeoutError,
    XianException,
)
from xian_py.formatting import format_dictionary
from xian_py.transaction import (
    PreparedTransaction,
    broadcast_tx_commit_async,
    broadcast_tx_nowait_async,
    broadcast_tx_wait_async,
    canonical_json,
    create_tx,
    get_nonce_async,
    prepare_transaction,
    simulate_tx_async,
    wait_for_tx_async,
)
from xian_py.wallet import Wallet


def _b64(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("utf-8")


class _FakeResponse(FakeJsonBody):
    def __init__(self, payload: dict, *, error: Exception | None = None):
        self.payload = payload
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self) -> None:
        if self.error is not None:
            raise self.error


class _FakeClientSession:
    def __init__(
        self,
        *,
        get_responses: list[_FakeResponse] | None = None,
        post_responses: list[_FakeResponse] | None = None,
    ):
        self.get_responses = list(get_responses or [])
        self.post_responses = list(post_responses or [])
        self.calls: list[tuple[str, str]] = []
        self.call_kwargs: list[dict[str, object]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url: str, **kwargs) -> _FakeResponse:
        self.calls.append(("get", url))
        self.call_kwargs.append(kwargs)
        return self.get_responses.pop(0)

    def post(self, url: str, **kwargs) -> _FakeResponse:
        self.calls.append(("post", url))
        self.call_kwargs.append(kwargs)
        return self.post_responses.pop(0)


@pytest.mark.parametrize("value", ["AA==", None])
def test_get_nonce_async_returns_zero_for_empty_response(value) -> None:
    fake_session = _FakeClientSession(
        post_responses=[
            _FakeResponse({"result": {"response": {"value": value}}}),
        ]
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        nonce = asyncio.run(get_nonce_async("http://node", "abc123"))

    assert nonce == 0
    assert fake_session.calls == [
        ("post", 'http://node/abci_query?path="/get_next_nonce/abc123"'),
    ]


def test_get_nonce_async_decodes_nonce_value() -> None:
    fake_session = _FakeClientSession(
        post_responses=[
            _FakeResponse({"result": {"response": {"value": _b64("7")}}}),
        ]
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        nonce = asyncio.run(get_nonce_async("http://node", "abc123"))

    assert nonce == 7


@pytest.mark.parametrize(
    "value",
    [
        _b64("-5"),
        _b64("1.5"),
        _b64(" 7 "),
        _b64("1_000"),
        _b64("\u0661"),
        _b64("07"),
        _b64(""),
        7,
    ],
)
def test_get_nonce_async_refuses_a_noncanonical_nonce(value) -> None:
    # A nonce is a canonical unsigned integer; anything else is a broken answer.
    fake_session = _FakeClientSession(
        post_responses=[_FakeResponse({"result": {"response": {"code": 0, "value": value}}})]
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        with pytest.raises(AbciError, match="Malformed nonce"):
            asyncio.run(get_nonce_async("http://node", "abc123"))


def test_simulate_tx_async_decodes_successful_response() -> None:
    payload = {"contract": "currency", "function": "transfer"}
    expected = {"chi_used": 42, "result": "ok"}
    fake_session = _FakeClientSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "code": 0,
                            "value": _b64(json.dumps(expected)),
                        }
                    }
                }
            )
        ]
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        result = asyncio.run(simulate_tx_async("http://node", payload))

    assert result == expected


def test_simulate_tx_async_encodes_runtime_numeric_values() -> None:
    payload = {
        "contract": "currency",
        "function": "transfer",
        "kwargs": {"amount": Decimal("12.5")},
    }
    fake_session = _FakeClientSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "code": 0,
                            "value": _b64(json.dumps({"chi_used": 1})),
                        }
                    }
                }
            )
        ]
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        asyncio.run(simulate_tx_async("http://node", payload))

    method, url = fake_session.calls[0]
    assert method == "post"
    encoded_payload = url.split("/simulate_tx/", 1)[1].split('"', 1)[0]
    decoded_payload = json.loads(bytes.fromhex(encoded_payload).decode("utf-8"))
    assert decoded_payload["kwargs"]["amount"] == {"__fixed__": "12.5"}


FULL_NODE = {
    "status": 1,
    "chi_used": 0,
    "result": "Simulation capacity exceeded on this node; retry later",
}


def _simulate(*answers: dict) -> tuple[dict, list, list]:
    """Simulate against a node that gives ``answers``; the result, the calls and the waits."""
    session = _FakeClientSession(
        post_responses=[
            _FakeResponse({"result": {"response": {"code": 0, "value": _b64(json.dumps(answer))}}})
            for answer in answers
        ]
    )
    wait = AsyncMock()
    with (
        patch("xian_py.transaction.aiohttp.ClientSession", return_value=session),
        patch("xian_py.transaction.asyncio.sleep", wait),
    ):
        result = asyncio.run(simulate_tx_async("http://node", {"contract": "currency"}))
    return result, session.calls, [call.args[0] for call in wait.await_args_list]


def test_simulate_tx_async_asks_a_full_node_again() -> None:
    done = {"status": 0, "chi_used": 7}
    result, calls, waits = _simulate(FULL_NODE, FULL_NODE, done)
    assert (result, len(calls), waits) == (done, 3, [0.1, 0.2])


def test_simulate_tx_async_gives_up_on_a_node_that_stays_full() -> None:
    result, calls, waits = _simulate(*[FULL_NODE] * 4)
    assert result == FULL_NODE
    assert len(calls) == 4
    assert waits == [0.1, 0.2, 0.4]


def test_simulate_tx_async_returns_every_other_failure_at_once() -> None:
    failed = {"status": 1, "chi_used": 9, "result": "Not enough coins to send."}
    result, calls, waits = _simulate(failed)
    assert (result, len(calls), waits) == (failed, 1, [])


def test_simulate_tx_async_wraps_error_response() -> None:
    fake_session = _FakeClientSession(
        post_responses=[
            _FakeResponse(
                {
                    "result": {
                        "response": {
                            "code": 1,
                            "log": "simulation failed",
                            "value": None,
                        }
                    }
                }
            )
        ]
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        with pytest.raises(XianException, match="simulation failed"):
            asyncio.run(
                simulate_tx_async(
                    "http://node",
                    {"contract": "currency", "function": "transfer"},
                )
            )


def test_get_nonce_async_wraps_http_errors() -> None:
    fake_session = _FakeClientSession(
        post_responses=[
            _FakeResponse(
                {},
                error=aiohttp.ClientConnectionError("boom"),
            )
        ]
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        with pytest.raises(XianException):
            asyncio.run(get_nonce_async("http://node", "abc123"))


def test_create_tx_formats_payload_and_signs_it() -> None:
    wallet = Wallet()
    payload = {
        "sender": wallet.public_key,
        "nonce": 1,
        "chi_supplied": 25,
        "contract": "currency",
        "function": "transfer",
        "kwargs": {"to": wallet.public_key, "amount": 5},
        "chain_id": "xian-local-1",
    }

    tx = create_tx(payload, wallet)

    expected_payload = format_dictionary(payload)
    canonical_payload = canonical_json(expected_payload)
    signature = tx["metadata"]["signature"]

    assert tx["payload"] == expected_payload
    assert wallet.verify_msg(canonical_payload, signature) is True
    assert wallet.verify_msg(json.dumps(expected_payload), signature) is False
    with pytest.raises(TransactionError, match="signer address"):
        create_tx(payload, Wallet())


def test_create_tx_signs_unicode_with_clean_canonical_json() -> None:
    wallet = Wallet()
    payload = {
        "sender": wallet.public_key,
        "nonce": 1,
        "chi_supplied": 25,
        "contract": "currency",
        "function": "transfer",
        "kwargs": {"memo": "snowman: \u2603", "to": wallet.public_key},
        "chain_id": "xian-local-1",
    }

    tx = create_tx(payload, wallet)
    signature = tx["metadata"]["signature"]

    assert wallet.verify_msg(canonical_json(tx["payload"]), signature) is True


def test_create_tx_normalizes_runtime_kwargs_before_signing() -> None:
    wallet = Wallet()
    payload = {
        "sender": wallet.public_key,
        "nonce": 1,
        "chi_supplied": 25,
        "contract": "currency",
        "function": "transfer",
        "kwargs": {
            "amount": ContractingDecimal("0.5"),
            "raw": b"abc",
            "units": 2**80,
            "to": wallet.public_key,
        },
        "chain_id": "xian-local-1",
    }

    tx = create_tx(payload, wallet)

    assert tx["payload"]["kwargs"]["amount"] == {"__fixed__": "0.5"}
    assert tx["payload"]["kwargs"]["raw"] == {"__bytes__": "616263"}
    assert tx["payload"]["kwargs"]["units"] == {"__big_int__": str(2**80)}
    assert wallet.verify_msg(
        canonical_json(tx["payload"]),
        tx["metadata"]["signature"],
    )


def test_create_tx_rejects_float_kwargs() -> None:
    wallet = Wallet()

    with pytest.raises(TypeError, match="binary float"):
        create_tx(
            {
                "sender": wallet.public_key,
                "nonce": 1,
                "chi_supplied": 25,
                "contract": "currency",
                "function": "transfer",
                "kwargs": {"amount": 1.5, "to": wallet.public_key},
                "chain_id": "xian-local-1",
            },
            wallet,
        )


def test_create_tx_rejects_non_object_kwargs() -> None:
    wallet = Wallet()

    with pytest.raises(XianException, match="Invalid payload provided"):
        create_tx(
            {
                "sender": wallet.public_key,
                "nonce": 1,
                "chi_supplied": 25,
                "contract": "currency",
                "function": "transfer",
                "kwargs": [],
                "chain_id": "xian-local-1",
            },
            wallet,
        )


def test_create_tx_rejects_boolean_integer_fields() -> None:
    wallet = Wallet()

    with pytest.raises(XianException, match="Invalid payload provided"):
        create_tx(
            {
                "sender": wallet.public_key,
                "nonce": True,
                "chi_supplied": 25,
                "contract": "currency",
                "function": "transfer",
                "kwargs": {"amount": 1, "to": wallet.public_key},
                "chain_id": "xian-local-1",
            },
            wallet,
        )


def test_create_tx_rejects_overflowing_integer_fields() -> None:
    wallet = Wallet()

    with pytest.raises(XianException, match="Invalid payload provided"):
        create_tx(
            {
                "sender": wallet.public_key,
                "nonce": 2**64,
                "chi_supplied": 25,
                "contract": "currency",
                "function": "transfer",
                "kwargs": {"amount": 1, "to": wallet.public_key},
                "chain_id": "xian-local-1",
            },
            wallet,
        )


def test_create_tx_rejects_invalid_payload() -> None:
    wallet = Wallet()

    with pytest.raises(XianException, match="Invalid payload provided"):
        create_tx({"contract": "currency"}, wallet)


def test_create_tx_rejects_empty_chain_id() -> None:
    wallet = Wallet()

    with pytest.raises(XianException, match="Invalid payload provided"):
        create_tx(
            {
                "sender": wallet.public_key,
                "nonce": 1,
                "chi_supplied": 25,
                "contract": "currency",
                "function": "transfer",
                "kwargs": {"to": wallet.public_key, "amount": 5},
                "chain_id": "",
            },
            wallet,
        )


def test_format_dictionary_rejects_non_string_keys() -> None:
    with pytest.raises(TypeError, match="Non-string key types not allowed"):
        format_dictionary({1: "invalid"})


@pytest.mark.parametrize(
    ("broadcast_fn", "method"),
    [
        (broadcast_tx_wait_async, "broadcast_tx_sync"),
        (broadcast_tx_nowait_async, "broadcast_tx_async"),
        (broadcast_tx_commit_async, "broadcast_tx_commit"),
    ],
)
def test_broadcast_tx_async_posts_tx_in_request_body(broadcast_fn, method: str) -> None:
    fake_session = _FakeClientSession(post_responses=[_FakeResponse({"result": {}})])
    wallet = Wallet()
    tx = create_tx(
        {
            "sender": wallet.public_key,
            "nonce": 1,
            "chi_supplied": 25,
            "contract": "currency",
            "function": "transfer",
            "kwargs": {"to": wallet.public_key, "amount": 5},
            "chain_id": "xian-local-1",
        },
        wallet,
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        asyncio.run(broadcast_fn("http://node", tx))

    assert fake_session.calls == [("post", "http://node/")]
    assert fake_session.call_kwargs == [
        {
            "json": {
                "jsonrpc": "2.0",
                "id": 1,
                "method": method,
                "params": {"tx": _b64(canonical_json(tx).encode().hex())},
            }
        }
    ]


@pytest.mark.parametrize(
    "broadcast", [broadcast_tx_wait_async, broadcast_tx_nowait_async, broadcast_tx_commit_async]
)
@pytest.mark.parametrize("returned_hash", ["B" * 64, 42])
def test_broadcast_rejects_an_unrelated_transaction_hash(broadcast, returned_hash):
    prepared = prepare_transaction(b'{"metadata": {}, "payload": {}}')
    response = {"result": {"hash": returned_hash, "code": 0}}
    session = _FakeClientSession(post_responses=[_FakeResponse(response)])

    with pytest.raises(RpcError, match="hash") as error:
        asyncio.run(broadcast("http://node", prepared, session=session))

    assert error.value.details["tx_hash"] == prepared.tx_hash


def test_prepare_transaction_preserves_json_and_matches_submitted_byte_hash() -> None:
    raw_variants = [
        b'{"payload":{"memo":"caf\\u00e9","amount":1},"metadata":{}}',
        '{ "metadata": {}, "payload": {"amount": 1, "memo": "caf\u00e9"} }'.encode(),
    ]

    prepared = [prepare_transaction(raw) for raw in raw_variants]

    assert [json.loads(item.json_bytes) for item in prepared] == [
        {"payload": {"memo": "caf\u00e9", "amount": 1}, "metadata": {}},
        {"metadata": {}, "payload": {"amount": 1, "memo": "caf\u00e9"}},
    ]
    assert [item.json_bytes for item in prepared] == raw_variants
    assert [item.submitted_bytes for item in prepared] == [
        raw.hex().encode("ascii") for raw in raw_variants
    ]
    assert [item.tx_hash for item in prepared] == [
        hashlib.sha256(raw.hex().encode("ascii")).hexdigest().upper() for raw in raw_variants
    ]
    assert prepared[0].tx_hash != prepared[1].tx_hash
    assert prepare_transaction(prepared[0]) is prepared[0]


@pytest.mark.parametrize(
    ("broadcast_fn", "method"),
    [
        (broadcast_tx_wait_async, "broadcast_tx_sync"),
        (broadcast_tx_nowait_async, "broadcast_tx_async"),
        (broadcast_tx_commit_async, "broadcast_tx_commit"),
    ],
)
def test_broadcast_prepared_transaction_posts_exact_submitted_bytes(
    broadcast_fn, method: str
) -> None:
    raw_tx = b'{ "metadata": {}, "payload": {"memo": "caf\\u00e9"} }\n'
    prepared_tx = prepare_transaction(raw_tx)

    fake_session = _FakeClientSession(
        post_responses=[_FakeResponse({"result": {"hash": prepared_tx.tx_hash.lower()}})]
    )
    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        asyncio.run(broadcast_fn("http://node", prepared_tx))

    assert isinstance(prepared_tx, PreparedTransaction)
    assert fake_session.calls == [("post", "http://node/")]
    assert fake_session.call_kwargs == [
        {
            "json": {
                "jsonrpc": "2.0",
                "id": 1,
                "method": method,
                "params": {"tx": _b64(raw_tx.hex())},
            }
        }
    ]
    assert prepared_tx.submitted_bytes == raw_tx.hex().encode("ascii")
    assert prepared_tx.tx_hash == hashlib.sha256(prepared_tx.submitted_bytes).hexdigest().upper()


def test_wait_for_tx_async_returns_decoded_transaction_once_found() -> None:
    prepared = prepare_transaction({"payload": {"contract": "currency", "function": "transfer"}})
    fake_session = _FakeClientSession(
        get_responses=[
            _FakeResponse({"error": {"message": "not found", "data": "missing"}}),
            _FakeResponse(
                {
                    "result": {
                        "sync_info": {
                            "latest_block_height": "0",
                        }
                    }
                }
            ),
            _FakeResponse(
                {
                    "result": {
                        "hash": prepared.tx_hash,
                        "height": "17",
                        "tx": base64.b64encode(prepared.submitted_bytes).decode(),
                        "tx_result": {
                            "code": 0,
                            "data": _b64(json.dumps({"status": 0, "result": "ok"})),
                        },
                    }
                }
            ),
        ]
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        result = asyncio.run(
            wait_for_tx_async(
                "http://node",
                prepared.tx_hash.lower(),
                timeout_seconds=1.0,
                poll_interval_seconds=0.0,
            )
        )

    assert result["result"]["tx"]["payload"]["function"] == "transfer"
    assert result["result"]["tx_result"]["data"]["result"] == "ok"


def test_wait_for_tx_async_retries_transient_transport_errors() -> None:
    tx_payload = {
        "payload": {
            "contract": "currency",
            "function": "transfer",
            "kwargs": {"amount": 1, "to": "bob"},
        }
    }

    with patch(
        "xian_py.transaction.get_tx_async",
        side_effect=[
            TransportError("connection reset by peer"),
            {
                "result": {
                    "tx": tx_payload,
                    "tx_result": {
                        "code": 0,
                        "data": {"status": 0, "result": "ok"},
                    },
                }
            },
        ],
    ) as get_tx_async:
        result = asyncio.run(
            wait_for_tx_async(
                "http://node",
                "abc123",
                timeout_seconds=1.0,
                poll_interval_seconds=0.0,
            )
        )

    assert result["result"]["tx"]["payload"]["function"] == "transfer"
    assert result["result"]["tx_result"]["data"]["result"] == "ok"
    assert get_tx_async.await_count == 2


@pytest.mark.parametrize("slow_lookup", [True, False])
def test_wait_for_tx_deadline_bounds_lookup_and_poll_sleep(slow_lookup: bool) -> None:
    async def lookup(*args, **kwargs):
        if slow_lookup:
            await asyncio.Event().wait()
        return {"error": {"message": "transaction not found"}}

    async def check_deadline():
        return await asyncio.wait_for(
            wait_for_tx_async(
                "http://node",
                "abc123",
                timeout_seconds=0.01,
                poll_interval_seconds=60,
                session=_FakeClientSession(get_responses=[_FakeResponse({})]),
            ),
            timeout=1,
        )

    expected = "not found" if slow_lookup else "transaction not found"
    with (
        patch("xian_py.transaction.get_tx_async", side_effect=lookup),
        pytest.raises(TxTimeoutError, match=f"abc123: {expected}$"),
    ):
        asyncio.run(check_deadline())


@pytest.mark.parametrize(
    ("latest_height", "earliest_height", "first_scan_height", "incomplete_index"),
    [(5, 1, 1, False), (10, 1, 3, False), (10, 9, 9, True)],
)
def test_wait_for_tx_async_falls_back_to_recent_block_scan(
    latest_height: int, earliest_height: int, first_scan_height: int, incomplete_index: bool
) -> None:
    tx_payload = {
        "payload": {
            "contract": "currency",
            "function": "transfer",
            "kwargs": {"amount": 1, "to": "bob"},
        }
    }
    tx_hex = json.dumps(tx_payload).encode("utf-8").hex()
    block_tx = _b64(tx_hex)
    tx_hash = hashlib.sha256(tx_hex.encode("ascii")).hexdigest().upper()

    fake_session = _FakeClientSession(
        get_responses=[
            _FakeResponse(
                {"result": {"hash": tx_hash}}
                if incomplete_index
                else {"error": {"message": "not found", "data": "missing"}}
            ),
            _FakeResponse(
                {
                    "result": {
                        "sync_info": {
                            "latest_block_height": str(latest_height),
                            "earliest_block_height": str(earliest_height),
                        }
                    }
                }
            ),
            _FakeResponse(
                {
                    "result": {
                        "block": {
                            "header": {"height": str(first_scan_height)},
                            "data": {
                                "txs": [block_tx],
                            },
                        }
                    }
                }
            ),
            _FakeResponse(
                {
                    "result": {
                        "height": str(first_scan_height),
                        "txs_results": [
                            {
                                "code": 0,
                                "data": _b64(json.dumps({"status": 0, "result": "ok"})),
                                "log": "",
                            }
                        ],
                    }
                }
            ),
        ]
    )

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        result = asyncio.run(
            wait_for_tx_async(
                "http://node",
                tx_hash,
                timeout_seconds=1.0,
                poll_interval_seconds=0.0,
            )
        )

    assert result["result"]["hash"] == tx_hash
    assert result["result"]["height"] == str(first_scan_height)
    assert result["result"]["tx"]["payload"]["kwargs"]["to"] == "bob"
    assert result["result"]["tx_result"]["data"]["result"] == "ok"
    assert fake_session.calls == [
        ("get", f"http://node/tx?hash=0x{tx_hash}"),
        ("get", "http://node/status"),
        ("get", f"http://node/block?height={first_scan_height}"),
        ("get", f"http://node/block_results?height={first_scan_height}"),
    ]


@pytest.mark.parametrize("next_height", [2, 4])
def test_wait_for_tx_scans_only_new_retained_blocks_after_the_first_scan(next_height: int) -> None:
    tx_hex = json.dumps({"payload": {"contract": "currency"}}).encode().hex()
    tx_hash = hashlib.sha256(tx_hex.encode("ascii")).hexdigest().upper()
    not_found = {"error": {"message": "transaction not found"}}
    session = _FakeClientSession(
        get_responses=[
            _FakeResponse(not_found),
            _FakeResponse({"result": {"sync_info": {"latest_block_height": "1"}}}),
            _FakeResponse({"result": {"block": {"header": {"height": "1"}, "data": {"txs": []}}}}),
            _FakeResponse(not_found),
            _FakeResponse({"result": {"sync_info": {"latest_block_height": "1"}}}),
            _FakeResponse(not_found),
            _FakeResponse(
                {
                    "result": {
                        "sync_info": {
                            "latest_block_height": str(next_height),
                            "earliest_block_height": str(next_height),
                        }
                    }
                }
            ),
            _FakeResponse(
                {
                    "result": {
                        "block": {
                            "header": {"height": str(next_height)},
                            "data": {"txs": [_b64(tx_hex)]},
                        }
                    }
                }
            ),
            _FakeResponse(
                {"result": {"height": str(next_height), "txs_results": [{"code": 0, "data": None}]}}
            ),
        ]
    )

    result = asyncio.run(
        wait_for_tx_async("http://node", tx_hash, poll_interval_seconds=0, session=session)
    )

    assert result["result"]["height"] == str(next_height)
    assert [url for _, url in session.calls if "/block?" in url] == [
        "http://node/block?height=1",
        f"http://node/block?height={next_height}",
    ]


@pytest.mark.parametrize(
    "unavailable",
    [
        {"error": {"data": "block at height 1 is temporarily unavailable"}},
        {"result": {"block": {"header": {"height": "2"}, "data": {"txs": []}}}},
        {"result": {"block": {"header": {"height": "1"}}}},
        {"result": {"block": {"header": {"height": "1"}, "data": {"txs": {}}}}},
        {"result": {"block": {"header": {"height": "1"}, "data": {"txs": ["!"]}}}},
    ],
)
def test_wait_for_tx_retries_a_temporarily_unavailable_block(unavailable: dict) -> None:
    tx_hex = json.dumps({"payload": {"contract": "currency"}}).encode().hex()
    tx_hash = hashlib.sha256(tx_hex.encode("ascii")).hexdigest().upper()
    block_url = "http://node/block?height=1"

    class Session(_FakeClientSession):
        def get(self, url: str, **kwargs) -> _FakeResponse:
            self.calls.append(("get", url))
            if url == f"http://node/tx?hash=0x{tx_hash}":
                return _FakeResponse({"error": {"message": "transaction indexing is disabled"}})
            if url == "http://node/status":
                return _FakeResponse({"result": {"sync_info": {"latest_block_height": "1"}}})
            if url == block_url:
                if self.calls.count(("get", block_url)) == 1:
                    return _FakeResponse(unavailable)
                return _FakeResponse(
                    {
                        "result": {
                            "block": {"header": {"height": "1"}, "data": {"txs": [_b64(tx_hex)]}}
                        }
                    }
                )
            assert url == "http://node/block_results?height=1"
            return _FakeResponse({"result": {"height": "1", "txs_results": [{"code": 0}]}})

    session = Session()

    result = asyncio.run(
        wait_for_tx_async(
            "http://node",
            tx_hash,
            timeout_seconds=0.25,
            poll_interval_seconds=0.001,
            session=session,
        )
    )

    assert result["result"]["hash"] == tx_hash
    assert session.calls.count(("get", block_url)) == 2


@pytest.mark.parametrize(
    "state_key",
    ["a b", "a+b", "a&b=c", "a#b", "a%41b", "a;b", "a?b", "ü", r"a\nb", 'a"b', "a\nb"],
)
def test_abci_query_async_sends_the_exact_path_over_http(state_key: str) -> None:
    """The node parses the URL query, then decodes quoted path parameters as JSON."""
    from urllib.parse import parse_qs, urlsplit

    from aiohttp import web

    from xian_py.transaction import abci_query_async

    path = f"/get/con_token.balances:{state_key}"
    raw_paths: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        raw_paths.append(request.raw_path)
        return web.json_response({"result": {"response": {"code": 0, "value": None}}})

    async def scenario() -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        try:
            await abci_query_async(f"http://127.0.0.1:{port}", path)
        finally:
            await runner.cleanup()

    asyncio.run(scenario())

    query = urlsplit(raw_paths[0]).query
    assert ";" not in query
    (quoted_path,) = parse_qs(query, keep_blank_values=True)["path"]
    assert json.loads(quoted_path) == path


@pytest.mark.parametrize(
    "broadcast_fn",
    [broadcast_tx_wait_async, broadcast_tx_nowait_async, broadcast_tx_commit_async],
)
def test_broadcast_returns_the_node_refusal_sent_with_http_503(broadcast_fn) -> None:
    refusal = {
        "jsonrpc": "2.0",
        "id": -1,
        "error": {
            "code": -32000,
            "message": "Node unavailable",
            "data": "transaction submission queue is full",
        },
    }
    http_503 = aiohttp.ClientResponseError(MagicMock(), (), status=503)
    fake_session = _FakeClientSession(post_responses=[_FakeResponse(refusal, error=http_503)])
    prepared_tx = prepare_transaction(b'{"payload":{},"metadata":{}}')

    with patch("xian_py.transaction.aiohttp.ClientSession", return_value=fake_session):
        assert asyncio.run(broadcast_fn("http://node", prepared_tx)) == refusal


@pytest.mark.parametrize(
    ("raised", "expected"),
    [(ValueError("bad url"), XianException), (TransportError("offline"), TransportError)],
)
def test_broadcast_reports_a_request_that_could_not_be_made(raised, expected) -> None:
    session = MagicMock()
    session.request.side_effect = raised
    prepared_tx = prepare_transaction(b'{"payload":{},"metadata":{}}')

    with pytest.raises(expected) as caught:
        asyncio.run(broadcast_tx_wait_async("http://node", prepared_tx, session=session))
    assert type(caught.value) is expected


def test_large_abci_query_keeps_simulation_payload_in_jsonrpc_body():
    from unittest.mock import AsyncMock, patch

    from xian_py.transaction import abci_query_async

    path = "/simulate_tx/" + "ab" * 131072
    success = {"result": {"response": {"code": 0}}}
    with patch("xian_py.transaction.request_json_async", AsyncMock(return_value=success)) as send:
        assert asyncio.run(abci_query_async("http://node", path)) == success
    assert send.await_args.args == ("POST", "http://node/")
    assert send.await_args.kwargs["request_kwargs"]["json"] == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "abci_query",
        "params": {"path": path},
    }
