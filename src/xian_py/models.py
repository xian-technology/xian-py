from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

from xian_py._coercion import coerce_int as _coerce_int


def _decode_json_mapping(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return None
        if isinstance(decoded, Mapping):
            return dict(decoded)
    return None


def _coerce_str(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def _coerce_json_scalar_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return value
        if decoded is None:
            return None
        if isinstance(decoded, (str, int, float, bool)):
            return str(decoded)
        return json.dumps(decoded, separators=(",", ":"))
    return str(value)


def _extract_receipt_chi_used(
    raw: Mapping[str, Any],
    execution: Mapping[str, Any] | None,
) -> int | None:
    candidates: list[Any] = []
    if execution is not None:
        candidates.append(execution.get("chi_used"))
    candidates.append(raw.get("chi_used"))

    result = raw.get("result")
    if isinstance(result, Mapping):
        tx_result = result.get("tx_result")
        if isinstance(tx_result, Mapping):
            data = tx_result.get("data")
            if isinstance(data, Mapping):
                candidates.append(data.get("chi_used"))
            candidates.extend((tx_result.get("chi_used"), tx_result.get("gas_used")))

    for candidate in candidates:
        chi_used = _coerce_int(candidate)
        if chi_used is not None:
            return chi_used
    return None


@dataclass(frozen=True)
class TransactionReceipt:
    success: bool
    tx_hash: str | None
    message: Any
    transaction: dict[str, Any] | None
    execution: dict[str, Any] | None
    raw: dict[str, Any]
    chi_used: int | None = None

    @classmethod
    def from_lookup(cls, raw: Mapping[str, Any]) -> "TransactionReceipt":
        raw_dict = dict(raw)
        result = raw_dict.get("result", {})
        execution = raw_dict.get("execution")
        message = raw_dict.get("message")
        tx_hash = result.get("hash") or raw_dict.get("tx_hash")
        return cls(
            success=bool(raw_dict.get("success")),
            tx_hash=tx_hash,
            message=message,
            transaction=raw_dict.get("transaction"),
            execution=execution if isinstance(execution, dict) else None,
            raw=raw_dict,
            chi_used=_extract_receipt_chi_used(
                raw_dict,
                execution if isinstance(execution, Mapping) else None,
            ),
        )


@dataclass(frozen=True)
class TransactionSubmission:
    submitted: bool
    accepted: bool | None
    finalized: bool
    tx_hash: str | None
    mode: str
    nonce: int
    chi_supplied: int
    chi_estimated: int | None
    message: Any
    response: dict[str, Any]
    receipt: TransactionReceipt | None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TransactionSubmission":
        raw_dict = dict(raw)
        receipt = raw_dict.get("receipt")
        return cls(
            submitted=bool(raw_dict.get("submitted")),
            accepted=raw_dict.get("accepted"),
            finalized=bool(raw_dict.get("finalized")),
            tx_hash=raw_dict.get("tx_hash"),
            mode=str(raw_dict.get("mode")),
            nonce=int(raw_dict.get("nonce", 0)),
            chi_supplied=int(raw_dict.get("chi_supplied", 0)),
            chi_estimated=raw_dict.get("chi_estimated"),
            message=raw_dict.get("message"),
            response=dict(raw_dict.get("response", {})),
            receipt=receipt
            if isinstance(receipt, TransactionReceipt)
            else TransactionReceipt.from_lookup(receipt)
            if isinstance(receipt, Mapping)
            else None,
        )


@dataclass(frozen=True)
class PerformanceStatus:
    enabled: bool
    execution_mode: str | None
    node_name: str | None
    chain_id: str | None
    global_metrics: dict[str, Any]
    recent_blocks: list[dict[str, Any]]
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "PerformanceStatus":
        raw_dict = dict(raw)
        return cls(
            enabled=bool(raw_dict.get("enabled")),
            execution_mode=raw_dict.get("execution_mode"),
            node_name=raw_dict.get("node_name"),
            chain_id=raw_dict.get("chain_id"),
            global_metrics=dict(raw_dict.get("global_metrics", {})),
            recent_blocks=list(raw_dict.get("recent_blocks", [])),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class NodeStatus:
    node_id: str | None
    moniker: str | None
    network: str | None
    latest_block_height: int | None
    latest_block_hash: str | None
    latest_app_hash: str | None
    latest_block_time_iso: str | None
    catching_up: bool | None
    raw: dict[str, Any]

    @classmethod
    def from_status_response(cls, raw: Mapping[str, Any]) -> "NodeStatus":
        raw_dict = dict(raw)
        result = raw_dict.get("result", {})
        node_info = result.get("node_info", {})
        sync_info = result.get("sync_info", {})

        latest_height = sync_info.get("latest_block_height")
        try:
            latest_height = int(latest_height) if latest_height is not None else None
        except (TypeError, ValueError):
            latest_height = None

        catching_up = sync_info.get("catching_up")
        if isinstance(catching_up, str):
            catching_up = catching_up.lower() == "true"

        return cls(
            node_id=node_info.get("id"),
            moniker=node_info.get("moniker"),
            network=node_info.get("network"),
            latest_block_height=latest_height,
            latest_block_hash=sync_info.get("latest_block_hash"),
            latest_app_hash=sync_info.get("latest_app_hash"),
            latest_block_time_iso=sync_info.get("latest_block_time"),
            catching_up=(bool(catching_up) if isinstance(catching_up, bool) else None),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class BdsStatus:
    worker_running: bool
    catchup_running: bool
    catching_up: bool
    queue_depth: int
    current_block_height: int | None
    height_lag: int | None
    indexed_height: int | None
    spool_pending_count: int
    alerts: list[dict[str, Any]]
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "BdsStatus":
        raw_dict = dict(raw)
        indexed = raw_dict.get("indexed", {})
        indexed_height = indexed.get("indexed_height") if isinstance(indexed, Mapping) else None
        return cls(
            worker_running=bool(raw_dict.get("worker_running")),
            catchup_running=bool(raw_dict.get("catchup_running")),
            catching_up=bool(raw_dict.get("catching_up")),
            queue_depth=int(raw_dict.get("queue_depth", 0)),
            current_block_height=raw_dict.get("current_block_height"),
            height_lag=raw_dict.get("height_lag"),
            indexed_height=indexed_height,
            spool_pending_count=int(raw_dict.get("spool_pending_count", 0)),
            alerts=list(raw_dict.get("alerts", [])),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class DeveloperRewardSummary:
    recipient_key: str | None
    total_rewards: str
    reward_count: int
    tx_count: int
    contract_count: int
    first_block_height: int | None
    last_block_height: int | None
    first_reward_at: str | None
    last_reward_at: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DeveloperRewardSummary":
        raw_dict = dict(raw)
        reward_count = raw_dict.get("reward_count", 0)
        tx_count = raw_dict.get("tx_count", 0)
        contract_count = raw_dict.get("contract_count", 0)
        return cls(
            recipient_key=raw_dict.get("recipient_key"),
            total_rewards=str(raw_dict.get("total_rewards", "0")),
            reward_count=int(reward_count),
            tx_count=int(tx_count),
            contract_count=int(contract_count),
            first_block_height=raw_dict.get("first_block_height"),
            last_block_height=raw_dict.get("last_block_height"),
            first_reward_at=raw_dict.get("first_reward_at"),
            last_reward_at=raw_dict.get("last_reward_at"),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class TokenBalance:
    contract: str
    balance: str | None
    name: str | None
    symbol: str | None
    logo_url: str | None
    last_tx_hash: str | None
    last_block_height: int | None
    updated_at: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TokenBalance":
        raw_dict = dict(raw)
        last_block_height = raw_dict.get("last_block_height")
        try:
            last_block_height = int(last_block_height) if last_block_height is not None else None
        except (TypeError, ValueError):
            last_block_height = None

        balance = raw_dict.get("balance")
        return cls(
            contract=str(raw_dict.get("contract", "")),
            balance=None if balance is None else str(balance),
            name=_coerce_json_scalar_str(raw_dict.get("name")),
            symbol=_coerce_json_scalar_str(raw_dict.get("symbol")),
            logo_url=_coerce_json_scalar_str(raw_dict.get("logo_url")),
            last_tx_hash=raw_dict.get("last_tx_hash"),
            last_block_height=last_block_height,
            updated_at=raw_dict.get("updated_at"),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class TokenBalancePage:
    available: bool
    address: str | None
    items: list[TokenBalance]
    total: int
    limit: int
    offset: int
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TokenBalancePage":
        raw_dict = dict(raw)
        raw_items = raw_dict.get("items", [])
        items = [TokenBalance.from_dict(item) for item in raw_items if isinstance(item, Mapping)]
        return cls(
            available=bool(raw_dict.get("available", False)),
            address=raw_dict.get("address"),
            items=items,
            total=int(raw_dict.get("total", len(items))),
            limit=int(raw_dict.get("limit", len(items))),
            offset=int(raw_dict.get("offset", 0)),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class TokenContract:
    contract: str
    name: str | None
    symbol: str | None
    logo_url: str | None
    last_tx_hash: str | None
    submitted_at_block: int | None
    submitted_at: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TokenContract":
        raw_dict = dict(raw)
        submitted_at_block = raw_dict.get("submitted_at_block")
        try:
            submitted_at_block = int(submitted_at_block) if submitted_at_block is not None else None
        except (TypeError, ValueError):
            submitted_at_block = None

        return cls(
            contract=str(raw_dict.get("contract", "")),
            name=_coerce_json_scalar_str(raw_dict.get("name")),
            symbol=_coerce_json_scalar_str(raw_dict.get("symbol")),
            logo_url=_coerce_json_scalar_str(raw_dict.get("logo_url")),
            last_tx_hash=raw_dict.get("last_tx_hash"),
            submitted_at_block=submitted_at_block,
            submitted_at=raw_dict.get("submitted_at"),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class TokenContractPage:
    available: bool
    items: list[TokenContract]
    total: int
    limit: int
    offset: int
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TokenContractPage":
        raw_dict = dict(raw)
        raw_items = raw_dict.get("items", [])
        items = [TokenContract.from_dict(item) for item in raw_items if isinstance(item, Mapping)]
        return cls(
            available=bool(raw_dict.get("available", False)),
            items=items,
            total=int(raw_dict.get("total", len(items))),
            limit=int(raw_dict.get("limit", len(items))),
            offset=int(raw_dict.get("offset", 0)),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class IndexedBlock:
    height: int | None
    block_hash: str | None
    tx_count: int | None
    app_hash: str | None
    block_time_iso: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "IndexedBlock":
        raw_dict = dict(raw)
        return cls(
            height=raw_dict.get("height"),
            block_hash=raw_dict.get("block_hash") or raw_dict.get("hash"),
            tx_count=raw_dict.get("tx_count"),
            app_hash=raw_dict.get("app_hash"),
            block_time_iso=raw_dict.get("block_time_iso"),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class IndexedTransaction:
    tx_hash: str | None
    block_height: int | None
    sender: str | None
    nonce: int | None
    contract: str | None
    function: str | None
    success: bool | None
    chi_used: int | None
    created: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "IndexedTransaction":
        raw_dict = dict(raw)
        return cls(
            tx_hash=raw_dict.get("tx_hash"),
            block_height=raw_dict.get("block_height"),
            sender=raw_dict.get("sender"),
            nonce=raw_dict.get("nonce"),
            contract=raw_dict.get("contract"),
            function=raw_dict.get("function"),
            success=raw_dict.get("success"),
            chi_used=raw_dict.get("chi_used"),
            created=raw_dict.get("created") or raw_dict.get("created_at"),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class LiveEvent:
    tx_hash: str | None
    block_height: int | None
    tx_index: int | None
    event_index: int | None
    contract: str | None
    event: str | None
    signer: str | None
    caller: str | None
    data_indexed: dict[str, Any] | None
    data: dict[str, Any] | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "LiveEvent":
        raw_dict = dict(raw)
        return cls(
            tx_hash=raw_dict.get("tx_hash"),
            block_height=raw_dict.get("block_height"),
            tx_index=raw_dict.get("tx_index"),
            event_index=raw_dict.get("event_index"),
            contract=raw_dict.get("contract"),
            event=raw_dict.get("event"),
            signer=raw_dict.get("signer"),
            caller=raw_dict.get("caller"),
            data_indexed=_decode_json_mapping(raw_dict.get("data_indexed")),
            data=_decode_json_mapping(raw_dict.get("data")),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class IndexedEvent:
    id: int | None
    tx_hash: str | None
    block_height: int | None
    tx_index: int | None
    event_index: int | None
    contract: str | None
    event: str | None
    signer: str | None
    caller: str | None
    data_indexed: dict[str, Any] | None
    data: dict[str, Any] | None
    created: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "IndexedEvent":
        raw_dict = dict(raw)
        return cls(
            id=raw_dict.get("id"),
            tx_hash=raw_dict.get("tx_hash"),
            block_height=raw_dict.get("block_height"),
            tx_index=raw_dict.get("tx_index"),
            event_index=raw_dict.get("event_index"),
            contract=raw_dict.get("contract"),
            event=raw_dict.get("event"),
            signer=raw_dict.get("signer"),
            caller=raw_dict.get("caller"),
            data_indexed=_decode_json_mapping(raw_dict.get("data_indexed")),
            data=_decode_json_mapping(raw_dict.get("data")),
            created=raw_dict.get("created") or raw_dict.get("created_at"),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class DexCandle:
    source: str | None
    market_id: str | None
    pair_id: int | None
    bucket_start: str | None
    bucket_end: str | None
    open: str | None
    high: str | None
    low: str | None
    close: str | None
    volume_token0: str | None
    volume_token1: str | None
    trade_count: int | None
    first_block_height: int | None
    last_block_height: int | None
    first_event_id: int | None
    last_event_id: int | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DexCandle":
        raw_dict = dict(raw)
        return cls(
            source=_coerce_str(raw_dict.get("source")),
            market_id=_coerce_str(raw_dict.get("market_id")),
            pair_id=_coerce_int(raw_dict.get("pair_id")),
            bucket_start=_coerce_str(raw_dict.get("bucket_start")),
            bucket_end=_coerce_str(raw_dict.get("bucket_end")),
            open=_coerce_str(raw_dict.get("open")),
            high=_coerce_str(raw_dict.get("high")),
            low=_coerce_str(raw_dict.get("low")),
            close=_coerce_str(raw_dict.get("close")),
            volume_token0=_coerce_str(raw_dict.get("volume_token0")),
            volume_token1=_coerce_str(raw_dict.get("volume_token1")),
            trade_count=_coerce_int(raw_dict.get("trade_count")),
            first_block_height=_coerce_int(raw_dict.get("first_block_height")),
            last_block_height=_coerce_int(raw_dict.get("last_block_height")),
            first_event_id=_coerce_int(raw_dict.get("first_event_id")),
            last_event_id=_coerce_int(raw_dict.get("last_event_id")),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class DexCandlePage:
    items: list[DexCandle]
    indexed_height: int | None
    next_before: str | None


@dataclass(frozen=True)
class ShieldedOutputTag:
    id: int | None
    tx_hash: str | None
    block_height: int | None
    tx_index: int | None
    contract: str | None
    function: str | None
    action: str | None
    output_index: int | None
    note_index: int | None
    commitment: str | None
    new_root: str | None
    payload_hash: str | None
    tag_kind: str | None
    tag_value: str | None
    created: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ShieldedOutputTag":
        raw_dict = dict(raw)
        return cls(
            id=raw_dict.get("id"),
            tx_hash=raw_dict.get("tx_hash"),
            block_height=raw_dict.get("block_height"),
            tx_index=raw_dict.get("tx_index"),
            contract=raw_dict.get("contract"),
            function=raw_dict.get("function"),
            action=raw_dict.get("action"),
            output_index=raw_dict.get("output_index"),
            note_index=raw_dict.get("note_index"),
            commitment=raw_dict.get("commitment"),
            new_root=raw_dict.get("new_root"),
            payload_hash=raw_dict.get("payload_hash"),
            tag_kind=raw_dict.get("tag_kind"),
            tag_value=raw_dict.get("tag_value"),
            created=raw_dict.get("created") or raw_dict.get("created_at"),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class ShieldedWalletHistoryEntry:
    output_id: int | None
    event_id: int | None
    tx_hash: str | None
    block_height: int | None
    tx_index: int | None
    contract: str | None
    function: str | None
    action: str | None
    output_index: int | None
    note_index: int | None
    commitment: str | None
    new_root: str | None
    payload_hash: str | None
    output_payload: str | None
    tag_kind: str | None
    tag_value: str | None
    created: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ShieldedWalletHistoryEntry":
        raw_dict = dict(raw)
        return cls(
            output_id=raw_dict.get("output_id"),
            event_id=raw_dict.get("event_id"),
            tx_hash=raw_dict.get("tx_hash"),
            block_height=raw_dict.get("block_height"),
            tx_index=raw_dict.get("tx_index"),
            contract=raw_dict.get("contract"),
            function=raw_dict.get("function"),
            action=raw_dict.get("action"),
            output_index=raw_dict.get("output_index"),
            note_index=raw_dict.get("note_index"),
            commitment=raw_dict.get("commitment"),
            new_root=raw_dict.get("new_root"),
            payload_hash=raw_dict.get("payload_hash"),
            output_payload=raw_dict.get("output_payload"),
            tag_kind=raw_dict.get("tag_kind"),
            tag_value=raw_dict.get("tag_value"),
            created=raw_dict.get("created") or raw_dict.get("created_at"),
            raw=raw_dict,
        )


@dataclass(frozen=True)
class StateEntry:
    key: str | None
    value: Any
    tx_hash: str | None
    block_height: int | None
    created: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "StateEntry":
        raw_dict = dict(raw)
        return cls(
            key=raw_dict.get("key"),
            value=raw_dict.get("value"),
            tx_hash=raw_dict.get("tx_hash"),
            block_height=raw_dict.get("block_height"),
            created=raw_dict.get("created") or raw_dict.get("created_at"),
            raw=raw_dict,
        )
