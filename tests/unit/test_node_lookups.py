"""Chain ID and transaction lookups against Malachite RPC responses."""

import asyncio
import json
from base64 import b64encode
from urllib.parse import urlsplit

import pytest

from xian_py.exception import RpcError, TxNotFoundError
from xian_py.transaction import prepare_transaction
from xian_py.xian_async import XianAsync

CHAIN_ID = "xian-launch-1"
UNKNOWN_HASH = "AB12" * 16

STATUS = {
    "jsonrpc": "2.0",
    "id": -1,
    "result": {
        "node_info": {"id": "node-1", "network": CHAIN_ID, "moniker": "validator"},
        "sync_info": {"latest_block_height": "12", "catching_up": False},
    },
}
TX_NOT_FOUND = {
    "jsonrpc": "2.0",
    "id": -1,
    "error": {
        "code": -32603,
        "message": "Internal error",
        "data": f"tx ({UNKNOWN_HASH}) not found",
    },
}
TX_BACKEND_FAILURE = {
    "jsonrpc": "2.0",
    "id": -1,
    "error": {
        "code": -32603,
        "message": "Internal error",
        "data": "node backend request failed",
    },
}


class _NodeResponse:
    def __init__(self, status: int, payload: dict):
        self.status = status
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self) -> dict:
        return self.payload

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")


class _NodeSession:
    """Answers by URL path; records every path it was asked for."""

    def __init__(self, routes: dict[str, tuple[int, dict]]):
        self.routes = routes
        self.paths: list[str] = []
        self.closed = False

    def request(self, method: str, url: str, **kwargs) -> _NodeResponse:
        path = urlsplit(url).path
        self.paths.append(path)
        status, payload = self.routes[path]
        return _NodeResponse(status, payload)

    async def close(self) -> None:
        self.closed = True


def _node(**extra: tuple[int, dict]) -> _NodeSession:
    return _NodeSession({"/status": (200, STATUS), **extra})


def _run(coro_factory):
    async def runner():
        return await coro_factory()

    return asyncio.run(runner())


def test_chain_id_comes_from_status_and_is_cached() -> None:
    session = _node()

    async def lookup():
        client = XianAsync("http://node", session=session)
        await client.ensure_chain_id()
        await client.ensure_chain_id()
        return client.chain_id

    assert _run(lookup) == CHAIN_ID
    assert session.paths == ["/status"]


def test_unknown_transaction_is_not_found_not_failed() -> None:
    session = _node(**{"/tx": (200, TX_NOT_FOUND)})

    async def lookup():
        client = XianAsync("http://node", chain_id=CHAIN_ID, session=session)
        return await client.get_tx(UNKNOWN_HASH)

    with pytest.raises(TxNotFoundError) as caught:
        _run(lookup)
    assert caught.value.details["tx_hash"] == UNKNOWN_HASH


def test_other_tx_lookup_errors_are_rpc_errors() -> None:
    session = _node(**{"/tx": (200, TX_BACKEND_FAILURE)})

    async def lookup():
        client = XianAsync("http://node", chain_id=CHAIN_ID, session=session)
        return await client.get_tx(UNKNOWN_HASH)

    with pytest.raises(RpcError, match="node backend request failed") as caught:
        _run(lookup)
    assert not isinstance(caught.value, TxNotFoundError)


def test_a_tx_lookup_error_without_data_reports_its_message() -> None:
    error = {"jsonrpc": "2.0", "id": -1, "error": {"code": -32603, "message": "Internal error"}}
    session = _node(**{"/tx": (200, error)})

    async def lookup():
        client = XianAsync("http://node", chain_id=CHAIN_ID, session=session)
        return await client.get_tx(UNKNOWN_HASH)

    with pytest.raises(RpcError, match="^Internal error$"):
        _run(lookup)


@pytest.mark.parametrize(
    ("hash_value", "height", "tx_result"),
    [(UNKNOWN_HASH, "17", {}), (UNKNOWN_HASH, "0", {"code": 0}), ("CDEF", "17", {"code": 0})],
)
def test_indexed_lookup_requires_receipt_evidence(hash_value, height, tx_result) -> None:
    tx = b64encode(json.dumps({"payload": {}}).encode().hex().encode()).decode()
    result = {
        "hash": hash_value,
        "height": height,
        "tx": tx,
        "tx_result": {"data": None, **tx_result},
    }
    session = _node(**{"/tx": (200, {"result": result})})

    async def lookup():
        client = XianAsync("http://node", chain_id=CHAIN_ID, session=session)
        return await client.get_tx(UNKNOWN_HASH)

    with pytest.raises(RpcError):
        _run(lookup)


@pytest.mark.parametrize("application_data", [{}, {"data": ""}])
def test_indexed_lookup_reports_execution_failure_without_application_data(
    application_data,
) -> None:
    prepared = prepare_transaction({"payload": {}})
    result = {
        "hash": prepared.tx_hash,
        "height": "17",
        "tx": b64encode(prepared.submitted_bytes).decode(),
        "tx_result": {"code": 1, "log": "execution failed", **application_data},
    }
    session = _node(**{"/tx": (200, {"result": result})})

    async def lookup():
        client = XianAsync("http://node", chain_id=CHAIN_ID, session=session)
        return await client.get_tx(prepared.tx_hash)

    receipt = _run(lookup)
    assert receipt.success is False
    assert receipt.message == "execution failed"


def test_indexed_lookup_checks_submitted_bytes_against_hash() -> None:
    requested = prepare_transaction({"payload": {"nonce": 1}})
    other = prepare_transaction({"payload": {"nonce": 2}})
    result = {
        "hash": requested.tx_hash,
        "height": "17",
        "tx": b64encode(other.submitted_bytes).decode(),
        "tx_result": {"code": 0},
    }
    session = _node(**{"/tx": (200, {"result": result})})

    async def lookup():
        client = XianAsync("http://node", chain_id=CHAIN_ID, session=session)
        return await client.get_tx(requested.tx_hash)

    with pytest.raises(RpcError):
        _run(lookup)
