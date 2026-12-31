"""
Module-level helpers used by :class:`xian_py.xian_async.XianAsync`.

Factored out of ``xian_async.py`` so the 2000+-line module stays focused
on the public async client surface. These helpers are private to the
``xian_py`` package — external callers should not import them.
"""

from __future__ import annotations

import ast
import asyncio
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from xian_runtime_types.encoding import decode

import xian_py.transaction as tr
from xian_py._coercion import coerce_int as _coerce_int
from xian_py.config import DEFAULT_VM_PROFILE
from xian_py.exception import RpcError, TransportError
from xian_py.models import LiveEvent
from xian_py.wallet import Wallet


def _rpc_ws_url(url: str) -> str:
    parsed = urlsplit(url)
    if not parsed.scheme:
        parsed = urlsplit(f"http://{url}")
    scheme = parsed.scheme.lower()

    if scheme in {"http", "ws"}:
        ws_scheme = "ws"
    elif scheme in {"https", "wss"}:
        ws_scheme = "wss"
    else:
        raise ValueError("websocket_url must use http(s):// or ws(s):// scheme")

    path = parsed.path.rstrip("/")
    if path.endswith("/websocket"):
        resolved_path = path
    elif not path:
        resolved_path = "/websocket"
    else:
        resolved_path = f"{path}/websocket"

    return urlunsplit((ws_scheme, parsed.netloc, resolved_path, "", ""))


def _rpc_graphql_url(url: str) -> str:
    parsed = urlsplit(url)
    if not parsed.scheme:
        parsed = urlsplit(f"http://{url}")
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError("node_url must use http(s):// scheme")

    path = parsed.path.rstrip("/")
    if path.endswith("/graphql"):
        resolved_path = path
    elif not path:
        resolved_path = "/graphql"
    else:
        resolved_path = f"{path}/graphql"

    return urlunsplit((scheme, parsed.netloc, resolved_path, "", ""))


def _decode_ws_tx_execution(payload: dict[str, Any], vm_profile: str) -> dict[str, Any] | None:
    tx_result = (
        payload.get("result", {})
        .get("data", {})
        .get("value", {})
        .get("TxResult", {})
        .get("result", {})
    )
    encoded = tx_result.get("data") if isinstance(tx_result, dict) else None
    if not isinstance(encoded, str) or not encoded:
        return None
    try:
        decoded = tr.decode_str(encoded)
    except Exception:
        return None
    if vm_profile == "xian_vm_v2":
        result = decode(decoded, vm_profile=vm_profile)
        return result if isinstance(result, dict) else None
    try:
        parsed = ast.literal_eval(decoded)
    except Exception:
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    try:
        loaded = json.loads(decoded)
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _ws_tx_metadata(
    payload: dict[str, Any],
    execution: dict[str, Any],
) -> tuple[str | None, int | None, int | None]:
    ws_result = payload.get("result", {})
    value = ws_result.get("data", {}).get("value", {})
    tx_result = value.get("TxResult", {})
    result = tx_result.get("result", {})
    tx_hash = None
    ws_events = ws_result.get("events")
    if isinstance(ws_events, dict):
        tx_hash_values = ws_events.get("tx.hash")
        if isinstance(tx_hash_values, list) and tx_hash_values:
            first_tx_hash = tx_hash_values[0]
            if isinstance(first_tx_hash, str):
                tx_hash = first_tx_hash
        elif isinstance(tx_hash_values, str):
            tx_hash = tx_hash_values
    if not isinstance(tx_hash, str):
        tx_hash = result.get("hash")
    if not isinstance(tx_hash, str):
        tx_hash = tx_result.get("hash")
    if not isinstance(tx_hash, str):
        tx_hash = execution.get("hash") if isinstance(execution, dict) else None
    block_height = _coerce_int(tx_result.get("height") or value.get("height"))
    tx_index = _coerce_int(tx_result.get("index"))
    return tx_hash if isinstance(tx_hash, str) else None, block_height, tx_index


def _matching_indexes(payload: dict[str, Any], count: int) -> set[int]:
    tx = payload["result"]["data"]["value"]["TxResult"]
    indexes = tx.get("matchedEventIndexes")
    if not isinstance(indexes, list) or not indexes:
        raise RpcError("node omitted or returned invalid matching event indexes")
    previous = -1
    for index in indexes:
        if type(index) is not int or not previous < index < count:
            raise RpcError("invalid matching event indexes in receipt order")
        previous = index
    return set(indexes)


def _extract_matching_live_events(
    payload: dict[str, Any],
    *,
    contract: str,
    event: str,
    filtered: bool = False,
    vm_profile: str = DEFAULT_VM_PROFILE,
) -> list[LiveEvent]:
    execution = _decode_ws_tx_execution(payload, vm_profile)
    if not isinstance(execution, dict):
        return []
    tx_hash, block_height, tx_index = _ws_tx_metadata(payload, execution)
    events = execution.get("events")
    if not isinstance(events, list):
        return []

    selected = _matching_indexes(payload, len(events)) if filtered else None
    matched: list[LiveEvent] = []
    for event_index, item in enumerate(events):
        if selected is not None and event_index not in selected:
            continue
        if not isinstance(item, dict):
            continue
        item_contract = str(item.get("contract", ""))
        item_event = str(item.get("event", "ContractEvent"))
        if item_contract != contract or item_event != event:
            continue

        data_indexed = item.get("data_indexed")
        normalized_indexed = dict(data_indexed) if isinstance(data_indexed, dict) else None
        data = item.get("data")
        normalized_data = dict(data) if isinstance(data, dict) else None

        matched.append(
            LiveEvent(
                tx_hash=tx_hash,
                block_height=block_height,
                tx_index=tx_index,
                event_index=event_index,
                contract=item_contract,
                event=item_event,
                signer=item.get("signer"),
                caller=item.get("caller"),
                data_indexed=normalized_indexed,
                data=normalized_data,
                raw=dict(item),
            )
        )
    return matched


def _graphql_event_node_to_dict(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": _coerce_int(node.get("id")),
        "tx_hash": node.get("txHash"),
        "block_height": _coerce_int(node.get("blockHeight")),
        "tx_index": _coerce_int(node.get("txIndex")),
        "event_index": _coerce_int(node.get("eventIndex")),
        "contract": node.get("contract"),
        "event": node.get("event"),
        "signer": node.get("signer"),
        "caller": node.get("caller"),
        "data_indexed": node.get("dataIndexed"),
        "data": node.get("data"),
        "created": node.get("created"),
        "raw": dict(node),
    }


def _validate_xian_wallet(wallet: Any) -> None:
    public_key = getattr(wallet, "public_key", None)
    sign_msg = getattr(wallet, "sign_msg", None)
    if (
        not callable(sign_msg)
        or not isinstance(public_key, str)
        or not Wallet.is_valid_key(public_key)
    ):
        raise TypeError(
            "wallet must expose an Ed25519 Xian account; use xian_py.Wallet "
            "or an equivalent signer with an Ed25519 public_key"
        )


async def receive_ws_json(ws: aiohttp.ClientWebSocketResponse) -> dict[str, Any]:
    """The next JSON object from a node WebSocket; other frames are skipped."""
    while True:
        msg = await ws.receive()
        if msg.type == aiohttp.WSMsgType.TEXT:
            try:
                payload = json.loads(msg.data)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                return payload
            continue
        if msg.type == aiohttp.WSMsgType.ERROR:
            raise TransportError(
                "Node WebSocket error",
                cause=ws.exception(),
            )
        if msg.type in (
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
        ):
            raise TransportError("Node WebSocket closed")


async def subscribe_ws(
    ws: aiohttp.ClientWebSocketResponse,
    *,
    subscription_id: str,
    query: str,
    timeout: aiohttp.ClientTimeout | None,
    on_early_message: Callable[[dict[str, Any]], None],
) -> None:
    """Bound the subscribe exchange, not the subsequent idle event stream."""
    limits = (timeout.sock_read, timeout.total) if timeout is not None else ()
    deadline = min((value for value in limits if value is not None and value > 0), default=None)
    async with asyncio.timeout(deadline):
        await ws.send_json(
            {
                "jsonrpc": "2.0",
                "method": "subscribe",
                "id": subscription_id,
                "params": {"query": query},
            }
        )
        while True:
            payload = await receive_ws_json(ws)
            if "error" in payload:
                raise RpcError(
                    payload.get("error", {}).get("message") or "Node subscription failed",
                    details=payload,
                )
            if payload.get("id") == subscription_id:
                return
            on_early_message(payload)
