"""
Transaction module for interacting with the Xian blockchain.

This module provides low-level async helpers. Use `Xian` for the supported
synchronous client surface.
"""

import asyncio
import hashlib
import json
import re
from asyncio import sleep, timeout
from base64 import b64decode, b64encode
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote

import aiohttp
from xian_accounts.hybrid import (
    AUTH_BYTES,
    COMPACT_TAG,
    OPENING_KEY_BYTES,
    OPENING_TAG,
    PAY_MAGIC,
    SCHEME,
    AccountRecord,
    compact_transaction,
    hex_bytes,
    opening_transaction,
    parse_opening,
    signed_payload,
)
from xian_runtime_types.encoding import decode, encode_wire, loads_wire_json
from xian_runtime_types.numeric_wire import SAFE_INTEGER

from xian_py.config import DEFAULT_VM_PROFILE, MAX_RESPONSE_BYTES, validate_wait_timing
from xian_py.exception import (
    AbciError,
    ResponseTooLargeError,
    RpcError,
    SimulationError,
    TransactionError,
    TransportError,
    TxTimeoutError,
    XianException,
)
from xian_py.formatting import check_format_of_payload, format_dictionary
from xian_py.models import TransactionAdmission
from xian_py.wallet import Wallet

# The scheme of a first transaction, which carries the public keys of its account.
OPENING_SCHEME = "xian_account_opening_v1"
_COMPACT_TAGS = (COMPACT_TAG, OPENING_TAG)


@dataclass(frozen=True)
class BroadcastOutcome:
    submitted: bool
    admission: TransactionAdmission
    message: Any = None
    tx_hash: str | None = None
    duplicate: bool = False


def _rpc_object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _is_result_code(code: Any) -> bool:
    return type(code) is int and 0 <= code <= 0xFFFF_FFFF


def has_execution_outcome(height: Any, tx_result: dict[str, Any]) -> bool:
    return _is_result_code(tx_result.get("code")) and bool(
        re.fullmatch(r"[0-9]*[1-9][0-9]*", str(height))
    )


def _classify_check_tx(check_tx: dict[str, Any], tx_hash: str | None) -> BroadcastOutcome:
    code = check_tx.get("code")
    log = check_tx.get("log")
    if not _is_result_code(code):
        return BroadcastOutcome(True, "unknown", log or "CheckTx outcome unavailable", tx_hash)
    if check_tx.get("codespace") == "mempool":
        # Malachite wraps node-level refusals in a CheckTx-shaped response.
        duplicate = code == 1 and log == "tx already exists in mempool"
        return BroadcastOutcome(
            code == 0 or duplicate, "unknown", log, tx_hash, duplicate=duplicate
        )
    if code == 0:
        return BroadcastOutcome(True, "accepted", tx_hash=tx_hash)
    return BroadcastOutcome(True, "rejected", log or "CheckTx failed", tx_hash)


def classify_broadcast_response(
    data: dict[str, Any], *, mode: Literal["async", "checktx", "commit"] = "checktx"
) -> BroadcastOutcome:
    """Classify a broadcast response without inferring admission from a receipt."""
    result = _rpc_object(data.get("result"))
    error = _rpc_object(data.get("error"))
    hash_value = result.get("hash")
    tx_hash = hash_value if isinstance(hash_value, str) else None
    check_tx = _rpc_object(result.get("check_tx"))
    if "error" in data:
        message = error.get("data") or error.get("message") or "RPC error"
        if mode == "commit":
            # A commit failure can arrive after the node admitted the transaction.
            raise TransportError(str(message), details={"response": data})
        return BroadcastOutcome(False, "unknown", message, tx_hash)
    if mode == "async":
        return BroadcastOutcome(True, "unknown", tx_hash=tx_hash)
    return _classify_check_tx(check_tx if mode == "commit" else result, tx_hash)


def _compact_wire(document) -> bytes:
    if (
        set(document) != {"payload", "metadata"}
        or type(document["payload"]) is not dict
        or not check_format_of_payload(document["payload"])
    ):
        raise ValueError("invalid compact spend")
    metadata = document["metadata"]
    auth = metadata.get("auth")
    if (
        set(metadata) != {"tx_format", "auth"}
        or type(auth) is not dict
        or (auth.get("scheme"), set(auth))
        not in (
            (SCHEME, {"scheme", "signature"}),
            (OPENING_SCHEME, {"scheme", "signature", "record"}),
        )
    ):
        raise ValueError("invalid compact spend authorization")
    payload = canonical_json(document["payload"]).encode()
    signature = hex_bytes(auth["signature"], AUTH_BYTES)
    if auth["scheme"] == SCHEME:
        return compact_transaction(payload, signature)
    return opening_transaction(AccountRecord.from_dict(auth["record"]), payload, signature)


@dataclass(frozen=True, slots=True)
class PreparedTransaction:
    """Immutable JSON and exact submitted transaction bytes derived from it."""

    json_bytes: bytes
    submitted_bytes: bytes = field(init=False)
    tx_hash: str = field(init=False)

    def __post_init__(self) -> None:
        json_bytes = bytes(self.json_bytes)
        try:
            decoded = json.loads(json_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Transaction bytes must contain valid UTF-8 JSON") from exc
        if not isinstance(decoded, dict):
            raise ValueError("Transaction JSON must contain an object")
        metadata = decoded.get("metadata")
        if (
            isinstance(metadata, dict)
            and "tx_format" in metadata
            and metadata["tx_format"] not in ("xian_account_v1", "xian_account_v2")
        ):
            raise ValueError("unknown account transaction format")
        if isinstance(metadata, dict) and metadata.get("tx_format") == "xian_account_v2":
            submitted_bytes = _compact_wire(decoded)
        else:
            submitted_bytes = json_bytes.hex().encode("ascii")
        object.__setattr__(self, "json_bytes", json_bytes)
        object.__setattr__(self, "submitted_bytes", submitted_bytes)
        object.__setattr__(
            self,
            "tx_hash",
            hashlib.sha256(submitted_bytes).hexdigest().upper(),
        )

    @property
    def rpc_hex(self) -> str:
        """Return the hex value for the node's URI-compatible transaction RPC."""
        if self.submitted_bytes.startswith(_COMPACT_TAGS):
            return self.submitted_bytes.hex()
        return self.submitted_bytes.decode("ascii")


def prepare_transaction(
    tx: PreparedTransaction | dict[str, Any] | str | bytes | bytearray | memoryview,
) -> PreparedTransaction:
    """Prepare the exact JSON, submitted bytes, and node transaction hash."""
    if isinstance(tx, PreparedTransaction):
        return tx
    if isinstance(tx, dict):
        json_bytes = canonical_json(tx).encode("utf-8")
    elif isinstance(tx, str):
        json_bytes = tx.encode("utf-8")
    elif isinstance(tx, (bytes, bytearray, memoryview)):
        json_bytes = bytes(tx)
    else:
        raise TypeError("Transaction must be a JSON object, JSON text, or prepared bytes")
    return PreparedTransaction(json_bytes)


def decode_str(encoded_data: str) -> str:
    return b64decode(encoded_data).decode("utf-8")


def _load_contract_json(text: str, vm_profile: str):
    return loads_wire_json(text) if vm_profile == "xian_vm_v2" else json.loads(text)


def _open_compact(raw: bytes) -> tuple[dict, bytes]:
    """The authorization and the signed payload of a compact transaction."""
    if raw.startswith(OPENING_TAG):
        record, signature, payload = parse_opening(raw)
        auth = {"scheme": OPENING_SCHEME, "record": record.to_dict(), "signature": signature.hex()}
        return auth, payload
    offset = len(COMPACT_TAG) + AUTH_BYTES
    signature, payload = raw[len(COMPACT_TAG) : offset], signed_payload(raw[offset:])
    if compact_transaction(payload, signature) != raw:
        raise ValueError("noncanonical compact transaction")
    return {"scheme": SCHEME, "signature": signature.hex()}, payload


def decode_dict(encoded_dict: str, *, vm_profile: str = DEFAULT_VM_PROFILE) -> dict:
    raw = b64decode(encoded_dict, validate=True)
    if raw.startswith(_COMPACT_TAGS):
        if vm_profile != "xian_vm_v2":
            raise ValueError("compact transactions require the v2 transaction wire")
        auth, payload_bytes = _open_compact(raw)
        payload = loads_wire_json(payload_bytes.decode("utf-8"))
        if (
            type(payload) is not dict
            or not check_format_of_payload(payload)
            or canonical_json(payload).encode() != payload_bytes
        ):
            raise ValueError("invalid compact transaction payload")
        return {
            "payload": payload,
            "metadata": {"tx_format": "xian_account_v2", "auth": auth},
        }
    decoded_tx = bytes.fromhex(raw.decode("ascii")).decode("utf-8")
    return _load_contract_json(decoded_tx, vm_profile)


_READ_CHUNK_BYTES = 64 * 1024


async def read_limited_body(response: Any, limit: int) -> bytes:
    """Read a response body, refusing it as soon as it passes ``limit`` bytes.

    A declared ``Content-Length`` over the limit is refused before reading; a
    chunked or undeclared body is read in chunks and abandoned at the limit.
    """
    url = str(response.url)
    if (response.content_length or 0) > limit:
        raise ResponseTooLargeError(limit, url=url)
    body = bytearray()
    async for chunk in response.content.iter_chunked(_READ_CHUNK_BYTES):
        body += chunk
        if len(body) > limit:
            raise ResponseTooLargeError(limit, url=url)
    return bytes(body)


async def request_json_async(
    method: str,
    url: str,
    *,
    session: aiohttp.ClientSession | None = None,
    raise_for_status: bool = False,
    request_kwargs: dict[str, Any] | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
    if session is None:
        async with aiohttp.ClientSession() as owned_session:
            return await request_json_async(
                method,
                url,
                session=owned_session,
                raise_for_status=raise_for_status,
                request_kwargs=request_kwargs,
                max_response_bytes=max_response_bytes,
            )

    request_kwargs = dict(request_kwargs or {})
    requester = getattr(session, "request", None)
    if requester is not None:
        request_context = requester(method, url, **request_kwargs)
    else:
        request_context = getattr(session, method.lower())(url, **request_kwargs)

    try:
        async with request_context as response:
            if raise_for_status and hasattr(response, "raise_for_status"):
                response.raise_for_status()
            payload = json.loads(await read_limited_body(response, max_response_bytes))
            if not isinstance(payload, dict):
                raise TransportError("Expected a JSON object in the RPC response")
            return payload
    except XianException:
        raise
    except Exception as exc:
        raise TransportError(exc) from exc


async def abci_query_async(
    node_url: str,
    path: str,
    *,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
    # Percent-encode delimiters such as + & # % ; so the node receives this exact path.
    quoted_path = quote(json.dumps(path, ensure_ascii=False), safe='/:=,"')
    if len(quoted_path) > 4096:
        # Simulations can carry a whole signed transaction. Keep it out of HTTP request lines.
        data = await request_json_async(
            "POST",
            f"{node_url.rstrip('/')}/",
            session=session,
            max_response_bytes=max_response_bytes,
            raise_for_status=True,
            request_kwargs={
                "json": {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "abci_query",
                    "params": {"path": path},
                }
            },
        )
    else:
        data = await request_json_async(
            "POST",
            f"{node_url}/abci_query?path={quoted_path}",
            session=session,
            max_response_bytes=max_response_bytes,
            raise_for_status=True,
        )
    if "error" in data:
        raise RpcError(
            data["error"].get("data") or data["error"].get("message") or "RPC error",
            details=data["error"],
        )

    result = data.get("result")
    response = result.get("response") if isinstance(result, dict) else None
    if not isinstance(response, dict):
        raise AbciError("Malformed ABCI query response", details={"path": path})
    if type(response.get("code", 0)) is not int or response.get("code", 0) != 0:
        raise AbciError(
            response.get("log") or "ABCI query failed",
            details={"path": path, "response": response},
        )

    return data


async def get_nonce_async(
    node_url: str,
    address: str,
    *,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> int:
    """
    Return next nonce for given address
    :param node_url: Node URL in format 'http://<IP>:<Port>'
    :param address: Wallet address for which the nonce will be returned
    :return: Next unused nonce
    """
    try:
        data = await abci_query_async(
            node_url,
            f"/get_next_nonce/{address}",
            session=session,
            max_response_bytes=max_response_bytes,
        )
    except XianException:
        raise
    except Exception as e:
        raise XianException(e) from e

    value = data["result"]["response"].get("value")

    # Data is None
    if value in (None, "AA=="):
        return 0

    try:
        nonce = decode_str(value)
    except (TypeError, ValueError):
        nonce = None
    if nonce is None or not re.fullmatch(r"0|[1-9][0-9]*", nonce):
        raise AbciError("Malformed nonce response", details={"address": address})
    return int(nonce)


async def get_tx_async(
    node_url: str,
    tx_hash: str,
    decode: bool = True,
    *,
    vm_profile: str = DEFAULT_VM_PROFILE,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict:
    """
    Return transaction either with encoded or decoded content
    :param node_url: Node URL in format 'http://<IP>:<Port>'
    :param tx_hash: Hash of transaction that gets retrieved
    :param decode: If TRUE, returned JSON data will be decoded
    :return: Transaction data in JSON
    """
    try:
        data = await request_json_async(
            "GET",
            f"{node_url}/tx?hash=0x{tx_hash}",
            session=session,
            max_response_bytes=max_response_bytes,
        )
    except XianException:
        raise
    except Exception as e:
        raise XianException(e) from e

    if not decode or "error" in data:
        return data

    return _decode_indexed_receipt(data, tx_hash, vm_profile)


def _decode_indexed_receipt(data: dict, tx_hash: str, vm_profile: str) -> dict:
    result = _rpc_object(data.get("result"))
    tx_result = _rpc_object(result.get("tx_result"))
    result_hash = result.get("hash")
    if (
        not isinstance(result_hash, str)
        or result_hash.upper() != tx_hash.upper()
        or not has_execution_outcome(result.get("height"), tx_result)
    ):
        raise RpcError("Invalid indexed transaction receipt", details={"tx_hash": tx_hash})
    if result.get("tx") is not None:
        if _hash_block_tx(result["tx"]) != tx_hash.upper():
            raise RpcError("Indexed transaction hash mismatch", details={"tx_hash": tx_hash})
        result["tx"] = decode_dict(result["tx"], vm_profile=vm_profile)
    if tx_result.get("data") not in (None, ""):
        tx_result["data"] = decode_execution_data(tx_result["data"], vm_profile=vm_profile)
    return data


def canonical_json(value: dict) -> str:
    return json.dumps(
        format_dictionary(deepcopy(value)),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def normalize_transaction_payload(payload: dict, *, vm_profile: str = DEFAULT_VM_PROFILE) -> dict:
    payload = dict(payload)
    if "kwargs" in payload:
        # Bound traversal before recursive formatting; wire tags are valid SDK inputs.
        payload["kwargs"] = json.loads(encode_wire(payload["kwargs"], vm_profile=vm_profile))
    return format_dictionary(payload)


# A node simulates only a few calls at once (two by default) and refuses more
# with this result.
_FULL_NODE_ANSWER = "Simulation capacity exceeded on this node; retry later"
_FULL_NODE_DELAYS_SECONDS = (0.1, 0.2, 0.4)


async def simulate_tx_async(
    node_url: str,
    payload: dict,
    *,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    vm_profile: str = DEFAULT_VM_PROFILE,
) -> dict:
    """Estimate the amount of chi a tx will cost.

    Asks a node without room for the simulation up to three more times."""
    encoded = encode_wire(payload, vm_profile=vm_profile).encode().hex()

    async def ask() -> dict:
        return await _request_simulation(
            node_url,
            encoded,
            session=session,
            max_response_bytes=max_response_bytes,
            vm_profile=vm_profile,
        )

    for delay in _FULL_NODE_DELAYS_SECONDS:
        simulation = await ask()
        if simulation.get("status") != 1 or simulation.get("result") != _FULL_NODE_ANSWER:
            return simulation
        await asyncio.sleep(delay)
    return await ask()


async def _request_simulation(
    node_url: str,
    encoded: str,
    *,
    session: aiohttp.ClientSession | None,
    max_response_bytes: int,
    vm_profile: str,
) -> dict:
    try:
        data = await abci_query_async(
            node_url,
            f"/simulate_tx/{encoded}",
            session=session,
            max_response_bytes=max_response_bytes,
        )
    except AbciError as e:
        raise SimulationError(str(e), cause=e, details=e.details) from e
    except XianException:
        raise
    except Exception as e:
        raise XianException(e) from e

    res = data["result"]["response"]

    if res["code"] != 0:
        raise SimulationError(res["log"], details=res)

    text = decode_str(res["value"])
    return decode(text, vm_profile=vm_profile) if vm_profile == "xian_vm_v2" else json.loads(text)


async def get_status_async(
    node_url: str,
    *,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
    return await request_json_async(
        "GET",
        f"{node_url}/status",
        session=session,
        max_response_bytes=max_response_bytes,
    )


async def get_block_async(
    node_url: str,
    height: int,
    *,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
    return await request_json_async(
        "GET",
        f"{node_url}/block?height={height}",
        session=session,
        max_response_bytes=max_response_bytes,
    )


async def get_block_results_async(
    node_url: str,
    height: int,
    *,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
    return await request_json_async(
        "GET",
        f"{node_url}/block_results?height={height}",
        session=session,
        max_response_bytes=max_response_bytes,
    )


def validated_signing_payload(payload: dict, sender: str, vm_profile: str) -> dict:
    payload = normalize_transaction_payload(payload, vm_profile=vm_profile)
    if not check_format_of_payload(payload):
        raise TransactionError("Invalid payload provided")
    if payload["sender"] != sender:
        raise TransactionError("signer address does not match payload sender")
    if vm_profile == "xian_vm_v2":
        for field in ("nonce", "chi_supplied"):
            if payload[field] > SAFE_INTEGER:
                raise TransactionError(f"{field} exceeds the maximum safe JSON integer")
    return payload


def create_tx(payload: dict, wallet: Wallet, *, vm_profile: str = DEFAULT_VM_PROFILE) -> dict:
    """
    Create offline transaction that can be broadcast
    :param payload: Transaction payload with following keys:
        chain_id: Network ID
        contract: Contract name to be executed
        function: Function name to be executed
        kwargs: Arguments for function
        nonce: Unique continuous number
        sender: Wallet address of sender
        chi: Max amount of chi to use
    :param wallet: Wallet object with public and private key
    :return: Encoded transaction data
    """
    if hasattr(wallet, "sign_transaction"):
        return wallet.sign_transaction(payload, vm_profile=vm_profile)
    payload = validated_signing_payload(payload, wallet.public_key, vm_profile)
    canonical_payload = canonical_json(payload)

    tx = {
        "payload": payload,
        "metadata": {"signature": wallet.sign_msg(canonical_payload)},
    }

    return json.loads(canonical_json(tx))


TransactionInput = PreparedTransaction | dict[str, Any] | str | bytes | bytearray | memoryview


async def _post_transaction(
    node_url: str,
    endpoint: str,
    tx: TransactionInput,
    session: aiohttp.ClientSession | None,
    max_response_bytes: int,
) -> dict:
    """POST the exact transaction bytes and return the node's JSON-RPC answer.

    The node can report a full submission queue with HTTP 503. Preserve
    the JSON-RPC error body so the caller can classify the refusal.
    """
    prepared_tx = prepare_transaction(tx)
    raw = prepared_tx.submitted_bytes
    body = len(COMPACT_TAG) + AUTH_BYTES
    if raw.startswith(OPENING_TAG):
        body += OPENING_KEY_BYTES
    binary = raw.startswith(_COMPACT_TAGS) and raw.startswith(PAY_MAGIC, body)
    if binary:
        request = {"headers": {"Content-Type": "application/octet-stream"}, "data": raw}
    else:
        request = {
            "json": {
                "jsonrpc": "2.0",
                "id": 1,
                "method": endpoint,
                "params": {"tx": b64encode(raw).decode("ascii")},
            }
        }
    try:
        response = await request_json_async(
            "POST",
            f"{node_url.rstrip('/')}/{endpoint if binary else ''}",
            session=session,
            max_response_bytes=max_response_bytes,
            request_kwargs=request,
        )
    except XianException:
        raise
    except Exception as e:
        raise XianException(e) from e

    returned_hash = _rpc_object(response.get("result")).get("hash")
    if returned_hash is not None and (
        not isinstance(returned_hash, str) or returned_hash.upper() != prepared_tx.tx_hash
    ):
        raise RpcError(
            "Broadcast transaction hash mismatch", details={"tx_hash": prepared_tx.tx_hash}
        )
    return response


async def broadcast_tx_commit_async(
    node_url: str,
    tx: TransactionInput,
    *,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict:
    """
    DO NOT USE IN PRODUCTION - ONLY FOR TESTS IN DEVELOPMENT!
    Submits a transaction to be included in the blockchain and
    returns the admission and block execution results.
    :param node_url: Node URL in format 'http://<IP>:<Port>'
    :param tx: Transaction object or exact UTF-8 JSON prepared for broadcast
    :return: JSON data with the transaction hash, block height, and execution result
    """
    return await _post_transaction(node_url, "broadcast_tx_commit", tx, session, max_response_bytes)


async def broadcast_tx_wait_async(
    node_url: str,
    tx: TransactionInput,
    *,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict:
    """
    Submits a transaction to be included in the blockchain and returns
    the response from CheckTx before block execution.
    :param node_url: Node URL in format 'http://<IP>:<Port>'
    :param tx: Transaction object or exact UTF-8 JSON prepared for broadcast
    :return: JSON data with tx hash and CheckTx result
    """
    return await _post_transaction(node_url, "broadcast_tx_sync", tx, session, max_response_bytes)


async def broadcast_tx_nowait_async(
    node_url: str,
    tx: TransactionInput,
    *,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict:
    """
    Submits a transaction to be included in the blockchain and returns
    immediately. Does not wait for CheckTx or DeliverTx results.

    This is the fastest broadcast method but provides no confirmation
    that the transaction was accepted or processed.

    :param node_url: Node URL in format 'http://<IP>:<Port>'
    :param tx: Transaction object or exact UTF-8 JSON prepared for broadcast
    """
    return await _post_transaction(node_url, "broadcast_tx_async", tx, session, max_response_bytes)


def _hash_block_tx(block_tx: str) -> str:
    try:
        submitted = b64decode(block_tx, validate=True)
    except (TypeError, ValueError) as exc:
        raise RpcError("Invalid block transaction encoding") from exc
    return hashlib.sha256(submitted).hexdigest().upper()


def decode_execution_data(value: Any, *, vm_profile: str) -> Any:
    if value in (None, ""):
        return value
    try:
        decoded = decode_str(value)
    except Exception:
        return value
    if vm_profile == "xian_vm_v2":
        return loads_wire_json(decoded)
    try:
        return json.loads(decoded)
    except json.JSONDecodeError:
        return decoded


def _receipt_error(error: Any) -> str | None:
    details = _rpc_object(error)
    return details.get("data") or details.get("message")


async def _read_receipt_block_txs(
    node_url: str, height: int, session: aiohttp.ClientSession | None, max_response_bytes: int
) -> list[str]:
    block = await get_block_async(
        node_url, height, session=session, max_response_bytes=max_response_bytes
    )
    if "error" in block:
        raise RpcError(
            _receipt_error(block["error"]) or "Block is unavailable",
            details={"height": height, "error": block["error"]},
        )
    payload = _rpc_object(_rpc_object(block.get("result")).get("block"))
    header = _rpc_object(payload.get("header"))
    if str(header.get("height")) != str(height):
        raise RpcError(
            "Block response height does not match the requested height", details={"height": height}
        )
    txs = _rpc_object(payload.get("data")).get("txs")
    if not isinstance(txs, list):
        raise RpcError("Block transactions are unavailable", details={"height": height})
    return txs


def _receipt_result(response: dict, height: int, index: int, tx_hash: str) -> dict:
    results = _rpc_object(response.get("result"))
    if str(results.get("height")) != str(height):
        raise RpcError(
            "Block results height does not match the requested height",
            details={"height": height},
        )
    entries = results.get("txs_results")
    if (
        not isinstance(entries, list)
        or index >= len(entries)
        or not isinstance(entries[index], dict)
    ):
        raise RpcError(
            "Transaction execution results are unavailable",
            details={"tx_hash": tx_hash, "height": height, "index": index},
        )
    tx_result = entries[index]
    if not _is_result_code(tx_result.get("code")):
        raise RpcError("Transaction execution result has no valid status code")
    return tx_result


@dataclass
class _ReceiptScan:
    node_url: str
    tx_hash: str
    vm_profile: str
    session: aiohttp.ClientSession | None
    max_response_bytes: int = MAX_RESPONSE_BYTES
    next_height: int | None = None

    async def poll(self) -> dict | None:
        status = await get_status_async(
            self.node_url, session=self.session, max_response_bytes=self.max_response_bytes
        )
        try:
            sync_info = status["result"]["sync_info"]
            latest = int(sync_info["latest_block_height"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        try:
            earliest = int(sync_info.get("earliest_block_height", 0))
        except (TypeError, ValueError, OverflowError):
            earliest = 0

        # Apply the eight-block window only once, even if the first lookup fails.
        start = latest - 7 if self.next_height is None else self.next_height
        return await self.scan(max(1, start, earliest), latest)

    async def scan(self, start_height: int, end_height: int) -> dict | None:
        for height in range(start_height, end_height + 1):
            # Retry this height until both the block and any matching result are readable.
            self.next_height = height
            txs = await _read_receipt_block_txs(
                self.node_url, height, self.session, self.max_response_bytes
            )
            for index, tx in enumerate(txs):
                if _hash_block_tx(tx) == self.tx_hash:
                    return await self.receipt(height, index, tx)
            self.next_height = height + 1
        return None

    async def receipt(self, height: int, index: int, tx: str) -> dict:
        response = await get_block_results_async(
            self.node_url, height, session=self.session, max_response_bytes=self.max_response_bytes
        )
        result = _receipt_result(response, height, index, self.tx_hash)
        data = decode_execution_data(result.get("data"), vm_profile=self.vm_profile)
        return {
            "result": {
                "hash": self.tx_hash,
                "height": str(height),
                "index": index,
                "tx": decode_dict(tx, vm_profile=self.vm_profile),
                "tx_result": {**result, "data": data},
            }
        }


async def _lookup_tx_in_recent_blocks_async(
    node_url: str,
    tx_hash: str,
    *,
    start_height: int,
    end_height: int,
    vm_profile: str = DEFAULT_VM_PROFILE,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict[str, Any] | None:
    """Scan an explicit range for the localnet workload client."""
    scanner = _ReceiptScan(node_url, tx_hash.upper(), vm_profile, session, max_response_bytes)
    return await scanner.scan(start_height, end_height)


async def wait_for_tx_async(
    node_url: str,
    tx_hash: str,
    *,
    vm_profile: str = DEFAULT_VM_PROFILE,
    timeout_seconds: float = 30.0,
    poll_interval_seconds: float = 0.25,
    session: aiohttp.ClientSession | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> dict:
    """
    Poll the node until a transaction becomes available or timeout expires.
    """
    validate_wait_timing(timeout_seconds, poll_interval_seconds)
    last_error: str | None = None
    scanner = _ReceiptScan(node_url, tx_hash.upper(), vm_profile, session, max_response_bytes)

    try:
        async with timeout(timeout_seconds):
            while True:
                try:
                    data = await get_tx_async(
                        node_url,
                        tx_hash,
                        vm_profile=vm_profile,
                        session=session,
                        max_response_bytes=max_response_bytes,
                    )
                except TransportError as exc:
                    last_error = str(exc)
                    await sleep(poll_interval_seconds)
                    continue
                except RpcError as exc:
                    last_error = str(exc)
                else:
                    if "error" not in data:
                        return data

                    last_error = _receipt_error(data["error"])
                try:
                    fallback = await scanner.poll()
                except (TransportError, RpcError) as exc:
                    # The block or its execution results may become available
                    # on the next poll. Leave the scan cursor in place.
                    last_error = str(exc)
                else:
                    if fallback is not None:
                        return fallback

                await sleep(poll_interval_seconds)
    except TimeoutError as exc:
        raise TxTimeoutError(
            f"Timed out waiting for transaction {tx_hash}: {last_error or 'not found'}"
        ) from exc
