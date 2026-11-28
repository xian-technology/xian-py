import ast
import asyncio
import inspect
import json
import re
from base64 import b64decode
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Optional

import aiohttp
from xian_runtime_types.decimal import ContractingDecimal, canonical_fixed
from xian_runtime_types.encoding import decode, decode_wire_numbers, loads_wire_json

import xian_py.transaction as tr
from xian_py._async_helpers import (
    _build_cometbft_event_query,
    _extract_matching_live_events,
    _graphql_event_node_to_dict,
    _rpc_graphql_url,
    _rpc_ws_url,
    _validate_xian_wallet,
)
from xian_py.application_clients import (
    AsyncContractClient,
    AsyncEventClient,
    AsyncStateKeyClient,
    AsyncTokenClient,
)
from xian_py.chi import chi_to_supply
from xian_py.config import (
    RetryEvent,
    XianClientConfig,
)
from xian_py.exception import (
    AbciError,
    RpcError,
    SimulationError,
    TransportError,
    TxNotFoundError,
    XianException,
)
from xian_py.markets import MARKET_HISTORY_QUERY, DexMarketHistory
from xian_py.models import (
    BdsStatus,
    DeveloperRewardSummary,
    DexCandle,
    DexCandlePage,
    IndexedBlock,
    IndexedEvent,
    IndexedTransaction,
    LiveEvent,
    NodeStatus,
    PerformanceStatus,
    ShieldedOutputTag,
    ShieldedWalletHistoryEntry,
    StateEntry,
    TokenBalancePage,
    TokenContractPage,
    TransactionReceipt,
    TransactionSubmission,
)
from xian_py.nonce import NonceState, Reservation
from xian_py.wallet import Wallet

_DUPLICATE_TX_RE = re.compile(r"tx already exists in (?:cache|mempool)", re.IGNORECASE)
_SIMULATION_DATETIME_RE = re.compile(
    r"(?<=:\s)(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)(?=[,}])"
)


def _executed_in_block(response: dict[str, Any], deliver_tx: dict[str, Any]) -> bool:
    """A commit response proves execution only with a zero code at a real height."""
    return deliver_tx.get("code", 1) == 0 and str(response.get("height") or "0") != "0"


def _require_executed(simulation: dict[str, Any]) -> dict[str, Any]:
    """A simulation whose call failed describes a transaction that fails."""
    if simulation.get("status") not in (None, 0):
        raise SimulationError(
            str(simulation.get("result") or "Simulation failed"),
            details=simulation,
        )
    return simulation


def _balance_value(balance: Any) -> int | ContractingDecimal:
    if isinstance(balance, (ContractingDecimal, int)):
        return balance
    if isinstance(balance, float):
        return int(balance) if balance.is_integer() else ContractingDecimal(str(balance))
    if isinstance(balance, str):
        return int(balance) if balance.isdigit() else ContractingDecimal(balance)
    raise TypeError(f"Unsupported balance type: {type(balance)}")


def _refused_by_node(result: TransactionSubmission) -> bool:
    """The node refused the transaction: CheckTx answered a nonzero code, or
    a sync/async broadcast got a JSON-RPC error (mempool full, catching up,
    too large), which CometBFT answers before its mempool takes the bytes.
    A commit-mode error can come after admission (inclusion timeout)."""
    response = result.response.get("result", {})
    code = response.get("check_tx", response).get("code")
    if code is not None:
        return code != 0
    return "error" in result.response and result.mode != "commit"


def _settle_nonce_reservation(
    state: NonceState, reservation: Reservation, result: TransactionSubmission
) -> None:
    """Release a refused nonce; keep an uncertain broadcast's nonce reserved."""
    if result.accepted is False and _refused_by_node(result):
        state.reject(reservation)
    elif result.accepted is False or (result.accepted is None and not result.finalized):
        state.quarantine(reservation)


def _failure_message(execution: Any, tx_result: dict[str, Any]) -> Any:
    """What a failed receipt reports: the execution's result or error, the
    raw execution data, or the node's log."""
    if isinstance(execution, dict):
        return execution.get("result") or execution.get("error") or execution
    if execution is not None:
        return execution
    return tx_result.get("log") or "Transaction failed"


def _tx_lookup_error(tx_hash: str, error: dict[str, Any]) -> Exception:
    """The exception for a ``/tx`` error answer: CometBFT reports a hash in
    no committed block as ``tx (<HASH>) not found`` (rpc/core/tx.go)."""
    message = error.get("data") or error.get("message") or "RPC error"
    if re.fullmatch(r"tx \([0-9A-Fa-f]+\) not found", str(message)):
        return TxNotFoundError(message, details={"tx_hash": tx_hash, **error})
    return RpcError(message, details=error)


class XianAsync:
    """Async version of the Xian class for non-blocking operations."""

    def __init__(
        self,
        node_url: str,
        chain_id: str = None,
        wallet: Wallet = None,
        *,
        config: XianClientConfig | None = None,
        session: Optional[aiohttp.ClientSession] = None,
        timeout: Optional[aiohttp.ClientTimeout] = None,
        connector: Optional[aiohttp.TCPConnector] = None,
    ):
        self.node_url = node_url.rstrip("/")
        self.chain_id = chain_id
        self.wallet = wallet if wallet else Wallet()
        _validate_xian_wallet(self.wallet)
        self.config = config or XianClientConfig()
        self._chain_id_set = chain_id is not None
        self._external_session = session
        transport = self.config.transport
        self._timeout = timeout or aiohttp.ClientTimeout(
            total=transport.total_timeout_seconds,
            sock_connect=transport.connect_timeout_seconds,
            sock_read=transport.read_timeout_seconds,
        )
        self._connector = connector
        self._session: Optional[aiohttp.ClientSession] = session
        self._nonce_states: dict[tuple[str | None, str], NonceState] = {}

    def _nonce_state(self, chain_id=None):
        scope = (chain_id or self.chain_id, self.wallet.public_key)
        if scope not in self._nonce_states:
            self._nonce_states[scope] = NonceState()
        return self._nonce_states[scope]

    async def _read_network_nonce(self):
        return await self._retry_read(
            lambda: tr.get_nonce_async(self.node_url, self.wallet.public_key, session=self.session)
        )

    async def __aenter__(self) -> "XianAsync":
        self.session
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            transport = self.config.transport
            connector = self._connector or aiohttp.TCPConnector(
                limit=transport.connection_limit,
                ttl_dns_cache=transport.dns_cache_ttl_seconds,
            )
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                connector=connector,
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and self._session is not self._external_session:
            await self._session.close()
        self._session = None

    def _resolve_cometbft_ws_url(self) -> str:
        websocket_url = self.config.watcher.websocket_url
        if websocket_url is None:
            websocket_url = self.node_url
        return _rpc_ws_url(websocket_url)

    def _resolve_bds_graphql_url(self) -> str:
        if self.config.graphql_url is not None:
            return self.config.graphql_url
        return _rpc_graphql_url(self.node_url)

    async def _graphql_query(
        self,
        query: str,
        *,
        variables: dict[str, Any],
    ) -> dict[str, Any]:
        async def do_request() -> dict[str, Any]:
            try:
                async with self.session.post(
                    self._resolve_bds_graphql_url(),
                    json={"query": query, "variables": variables},
                    headers={"Content-Type": "application/json"},
                ) as response:
                    if hasattr(response, "raise_for_status"):
                        response.raise_for_status()
                    payload = await response.json()
            except XianException:
                raise
            except Exception as exc:
                raise TransportError(exc) from exc

            if not isinstance(payload, dict):
                raise XianException("Unexpected GraphQL payload")
            if "errors" in payload:
                raise XianException(
                    "GraphQL query failed",
                    details={"errors": payload["errors"]},
                )

            data = payload.get("data")
            if not isinstance(data, dict):
                raise XianException("Unexpected GraphQL payload")
            return data

        return await self._retry_read(do_request)

    async def _graphql_list_events(
        self,
        contract: str,
        event: str,
        *,
        limit: int,
        offset: int,
        after_id: int | None,
    ) -> list[IndexedEvent]:
        query = """
        query ListEvents(
          $contract: String!
          $event: String!
          $limit: Int!
          $offset: Int!
        ) {
          allEvents(
            first: $limit
            offset: $offset
            orderBy: ROW_ID_DESC
            condition: {contract: $contract, event: $event}
          ) {
            edges {
              node {
                id: rowId
                txHash
                contract
                event
                signer
                caller
                dataIndexed
                data
                created: createdAt
                transactionByTxHash {
                  blockHeight
                }
              }
            }
          }
        }
        """
        variables: dict[str, Any] = {
            "contract": contract,
            "event": event,
            "limit": limit,
            "offset": offset,
        }

        if after_id is not None:
            query = """
            query ListEventsAfter(
              $contract: String!
              $event: String!
              $limit: Int!
              $afterId: BigInt!
            ) {
              allEvents(
                first: $limit
                orderBy: ROW_ID_ASC
                condition: {contract: $contract, event: $event}
                filter: {rowId: {greaterThan: $afterId}}
              ) {
                edges {
                  node {
                    id: rowId
                    txHash
                    contract
                    event
                    signer
                    caller
                    dataIndexed
                    data
                    created: createdAt
                    transactionByTxHash {
                      blockHeight
                    }
                  }
                }
              }
            }
            """
            variables = {
                "contract": contract,
                "event": event,
                "limit": limit,
                "afterId": str(after_id),
            }

        data = await self._graphql_query(query, variables=variables)
        edges = data.get("allEvents", {}).get("edges", [])
        if not isinstance(edges, list):
            raise XianException("Unexpected GraphQL event payload")

        events: list[IndexedEvent] = []
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            node = edge.get("node")
            if not isinstance(node, dict):
                continue
            events.append(IndexedEvent.from_dict(_graphql_event_node_to_dict(node)))
        return events

    async def _graphql_get_events_for_tx(
        self,
        tx_hash: str,
    ) -> list[IndexedEvent]:
        query = """
        query EventsForTx($txHash: String!) {
          allEvents(
            first: 1000
            orderBy: ROW_ID_ASC
            filter: {txHash: {equalTo: $txHash}}
          ) {
            edges {
              node {
                id: rowId
                txHash
                contract
                event
                signer
                caller
                dataIndexed
                data
                created: createdAt
                transactionByTxHash {
                  blockHeight
                }
              }
            }
          }
        }
        """
        data = await self._graphql_query(query, variables={"txHash": tx_hash})
        edges = data.get("allEvents", {}).get("edges", [])
        if not isinstance(edges, list):
            raise XianException("Unexpected GraphQL event payload")

        events: list[IndexedEvent] = []
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            node = edge.get("node")
            if not isinstance(node, dict):
                continue
            events.append(IndexedEvent.from_dict(_graphql_event_node_to_dict(node)))
        return events

    async def ensure_chain_id(self) -> None:
        if not self._chain_id_set:
            self.chain_id = await self.get_chain_id()
            self._chain_id_set = True

    async def _emit_retry_event(
        self,
        *,
        operation: Literal["read", "broadcast"],
        attempt: int,
        max_attempts: int,
        next_delay_seconds: float,
        error: Exception,
    ) -> None:
        callback = self.config.retry.on_retry
        if callback is None:
            return

        event = RetryEvent(
            operation=operation,
            attempt=attempt,
            max_attempts=max_attempts,
            next_delay_seconds=max(next_delay_seconds, 0.0),
            error=error,
        )
        try:
            result = callback(event)
            if inspect.isawaitable(result):
                await result
        except Exception:
            # Retry callbacks are observability hooks and should not change the
            # retry outcome if the handler itself fails.
            return

    async def _retry_read(self, operation):
        retry = self.config.retry
        attempts = max(retry.max_attempts, 1)
        delay = max(retry.initial_delay_seconds, 0.0)

        for attempt in range(1, attempts + 1):
            try:
                return await operation()
            except Exception as exc:
                if not self._is_retryable_read_error(exc) or attempt >= attempts:
                    raise
                await self._emit_retry_event(
                    operation="read",
                    attempt=attempt,
                    max_attempts=attempts,
                    next_delay_seconds=delay,
                    error=exc,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                delay = min(
                    max(delay * retry.backoff_multiplier, delay),
                    retry.max_delay_seconds,
                )

    async def _retry_broadcast(self, operation):
        retry = self.config.retry
        attempts = max(retry.max_attempts, 1)
        delay = max(retry.initial_delay_seconds, 0.0)

        for attempt in range(1, attempts + 1):
            try:
                return await operation()
            except Exception as exc:
                if (
                    not retry.retry_transport_errors
                    or not isinstance(exc, TransportError)
                    or attempt >= attempts
                ):
                    raise
                await self._emit_retry_event(
                    operation="broadcast",
                    attempt=attempt,
                    max_attempts=attempts,
                    next_delay_seconds=delay,
                    error=exc,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                delay = min(
                    max(delay * retry.backoff_multiplier, delay),
                    retry.max_delay_seconds,
                )

    def _is_retryable_read_error(self, exc: Exception) -> bool:
        retry = self.config.retry
        if retry.retry_transport_errors and isinstance(exc, TransportError):
            return True
        if retry.retry_rpc_errors and isinstance(exc, RpcError):
            return True
        return False

    @staticmethod
    def _duplicate_tx_log(data: dict[str, Any]) -> str | None:
        """Return the node's duplicate-transaction message from any broadcast mode."""
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        response = data.get("result") if isinstance(data.get("result"), dict) else {}
        check_tx = response.get("check_tx") if isinstance(response.get("check_tx"), dict) else {}
        for message in (
            error.get("data"),
            error.get("message"),
            response.get("log"),
            check_tx.get("log"),
        ):
            if isinstance(message, str) and _DUPLICATE_TX_RE.search(message):
                return message
        return None

    @staticmethod
    def _registry_value(path: str, response: dict) -> dict | None:
        from xian_accounts.hybrid import AccountRecord

        from xian_py.hybrid import committed_policy_version

        value = response.get("value")
        if value == "AA==":
            return None
        try:
            if not isinstance(value, str) or not value:
                raise ValueError("missing registry value")
            record = decode_wire_numbers(
                loads_wire_json(b64decode(value, validate=True).decode("utf-8"))
            )
            if path == "/get/_accounts.policy":
                committed_policy_version(record)
            else:
                AccountRecord.from_dict(record)
            return record
        except (TypeError, ValueError) as exc:
            raise AbciError("Malformed account registry response", details={"path": path}) from exc

    async def _abci_query_value(self, path: str) -> Any:
        data = await self._retry_read(
            lambda: tr.abci_query_async(
                self.node_url,
                path,
                session=self.session,
            )
        )
        response = data["result"]["response"]
        if path == "/get/_accounts.policy" or path.startswith("/get/_accounts.records:"):
            return self._registry_value(path, response)
        byte_string = response["value"]
        type_of_data = response.get("info")

        if byte_string is None or byte_string == "AA==":
            return None

        text = tr.decode_str(byte_string)
        if type_of_data == "json":
            return json.loads(text)
        if self.config.vm_profile == "xian_vm_v2":
            if type_of_data == "int":
                value = int(text)
                if str(value) != text or value.bit_length() > 512:
                    raise ValueError("Invalid V2 integer state")
                return value
            if type_of_data == "decimal":
                return decode_wire_numbers({"__fixed__": text})
            if type_of_data in {"dict", "list"}:
                return decode(text, vm_profile=self.config.vm_profile)
        return self._decode_abci_value(
            text,
            type_of_data,
        )

    async def refresh_nonce(self) -> int:
        """Refresh without releasing an unresolved automatic submission."""
        await self.ensure_chain_id()
        state = self._nonce_state()
        async with state.send_lock:
            return await state.reserve(self._read_network_nonce, refresh=True)

    async def get_tx(self, tx_hash: str) -> TransactionReceipt:
        """Return the decoded receipt of a committed transaction.

        Raises ``TxNotFoundError`` when no committed block holds the hash (the
        transaction is pending or unknown, which is not a failure: resending
        it could execute it twice) and ``RpcError`` for any other lookup error.
        """
        data = await self._retry_read(
            lambda: tr.get_tx_async(
                self.node_url,
                tx_hash,
                vm_profile=self.config.vm_profile,
                session=self.session,
            )
        )
        if "error" in data:
            raise _tx_lookup_error(tx_hash, data["error"])
        return self._normalize_tx_lookup(data)

    async def get_balance(
        self,
        address: str = None,
        contract: str = "currency",
    ) -> int | ContractingDecimal:
        address = address or self.wallet.public_key
        payload = {
            "contract": contract,
            "function": "balance_of",
            "kwargs": {"address": address},
            "sender": address,
        }
        try:
            simulation = await tr.simulate_tx_async(
                self.node_url,
                payload,
                vm_profile=self.config.vm_profile,
                session=self.session,
            )
            return _balance_value(_require_executed(simulation)["result"])
        except Exception:
            try:
                balance = await self._abci_query_value(f"/get/{contract}.balances:{address}")
                return _balance_value(balance)
            except Exception as exc:
                raise XianException(exc) from exc

    def _normalize_tx_lookup(self, data: dict[str, Any]) -> TransactionReceipt:
        normalized = dict(data)
        result = normalized.get("result", {})
        tx = result.get("tx")
        tx_result = result.get("tx_result", {})
        execution = tx_result.get("data")

        if tx is not None:
            normalized["transaction"] = tx
        if isinstance(execution, dict):
            if self.config.vm_profile == "xian_vm_v2":
                execution = decode_wire_numbers(execution)
            normalized["execution"] = execution

        normalized["success"] = tx_result.get("code") == 0
        if not normalized["success"]:
            normalized["message"] = _failure_message(execution, tx_result)

        return TransactionReceipt.from_lookup(normalized)

    async def wait_for_tx(
        self,
        tx_hash: str,
        *,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
    ) -> TransactionReceipt:
        """Wait until a transaction can be retrieved from the node."""
        timeout_seconds = (
            self.config.submission.timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        poll_interval_seconds = (
            self.config.submission.poll_interval_seconds
            if poll_interval_seconds is None
            else poll_interval_seconds
        )
        data = await self._retry_read(
            lambda: tr.wait_for_tx_async(
                self.node_url,
                tx_hash,
                vm_profile=self.config.vm_profile,
                timeout_seconds=timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                session=self.session,
            )
        )
        return self._normalize_tx_lookup(data)

    async def estimate_chi(
        self,
        contract: str,
        function: str,
        kwargs: dict,
        *,
        nonce: int | None = None,
    ) -> dict[str, Any]:
        """Simulate the call; ``estimated`` is the chi it used (see ``chi_to_supply``).

        ``nonce`` is the nonce the transaction will be signed with: its
        digits are bytes the transaction pays for. Without it the node sizes
        the envelope with the sender's committed next nonce, which ignores
        transactions still in the mempool.
        """
        payload = {
            "contract": contract,
            "function": function,
            "kwargs": kwargs,
            "sender": self.wallet.public_key,
        }
        if nonce is not None:
            payload["nonce"] = nonce
        simulation = await self._retry_read(
            lambda: tr.simulate_tx_async(
                self.node_url,
                payload,
                vm_profile=self.config.vm_profile,
                session=self.session,
            )
        )
        return {"estimated": int(simulation["chi_used"]), "simulation": simulation}

    async def _reserve_nonce(self, explicit_nonce: int | None, chain_id=None) -> int:
        if explicit_nonce is not None:
            return explicit_nonce
        return await self._nonce_state(chain_id).reserve(self._read_network_nonce)

    async def send_tx(
        self,
        contract: str,
        function: str,
        kwargs: dict,
        chi: int | None = None,
        nonce: int = None,
        chain_id: str = None,
        mode: Literal["async", "checktx", "commit"] | None = None,
        wait_for_tx: bool | None = None,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
    ) -> TransactionSubmission:
        """Submit in nonce order; uncertain broadcasts retain their reservation."""
        if chain_id is None:
            await self.ensure_chain_id()
            chain_id = self.chain_id
        if nonce is not None:
            return await self._send_tx(
                contract=contract,
                function=function,
                kwargs=kwargs,
                chi=chi,
                nonce=nonce,
                chain_id=chain_id,
                mode=mode,
                wait_for_tx=wait_for_tx,
                timeout_seconds=timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
            )
        state = self._nonce_state(chain_id)
        async with state.send_lock:
            reservation = Reservation()
            try:
                result = await self._send_tx(
                    contract=contract,
                    function=function,
                    kwargs=kwargs,
                    chi=chi,
                    nonce=nonce,
                    chain_id=chain_id,
                    mode=mode,
                    wait_for_tx=wait_for_tx,
                    timeout_seconds=timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                    _reservation=reservation,
                )
            except BaseException as exc:
                if reservation.nonce is not None:
                    if reservation.broadcast_started:
                        state.quarantine(reservation)
                        if isinstance(exc, XianException):
                            exc.details.update(nonce=reservation.nonce, tx_hash=reservation.tx_hash)
                    else:
                        state.release(reservation)
                raise
            _settle_nonce_reservation(state, reservation, result)
            return result

    async def _send_tx(
        self,
        contract: str,
        function: str,
        kwargs: dict,
        chi: int | None = None,
        nonce: int = None,
        chain_id: str = None,
        mode: Literal["async", "checktx", "commit"] | None = None,
        wait_for_tx: bool | None = None,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
        _reservation: Reservation | None = None,
    ) -> TransactionSubmission:
        """Send a transaction using an explicit broadcast mode on a resolved chain."""
        mode, wait_for_tx, wait_options = self._submission_settings(
            mode, wait_for_tx, timeout_seconds, poll_interval_seconds
        )

        async def wait(tx_hash: str) -> TransactionReceipt:
            return await self.wait_for_tx(tx_hash, **wait_options)

        reservation = _reservation or Reservation()
        reservation.nonce = await self._reserve_nonce(nonce, chain_id)

        estimated_stamps: int | None = None
        supplied_stamps = chi
        if supplied_stamps is None:
            estimated_stamps, supplied_stamps = await self._automatic_chi(
                contract, function, kwargs, reservation.nonce
            )
        wallet = self.wallet
        if hasattr(wallet, "with_committed_policy") and wallet.policy_version != 2:
            from xian_py.hybrid import committed_policy_version

            if wallet.chain_id != chain_id:
                raise ValueError("the active backup belongs to a different chain")
            policy = await self.get_state("_accounts", "policy")
            version = committed_policy_version(policy)
            record = None
            if version == 2:
                record = await self.get_state("_accounts", "records", wallet.public_key)
            wallet = self.wallet.with_committed_policy(policy, record)
            self.wallet = wallet
        tx = tr.create_tx(
            {
                "chain_id": chain_id,
                "contract": contract,
                "function": function,
                "kwargs": kwargs,
                "nonce": reservation.nonce,
                "sender": self.wallet.public_key,
                "chi_supplied": supplied_stamps,
            },
            wallet,
            vm_profile=self.config.vm_profile,
        )
        prepared_tx = tr.prepare_transaction(tx)
        reservation.tx_hash = prepared_tx.tx_hash
        reserved_nonce = reservation.nonce

        result: dict[str, Any] = {
            "submitted": False,
            "accepted": False,
            "finalized": False,
            "message": None,
            "tx_hash": None,
            "mode": mode,
            "nonce": reserved_nonce,
            "chi_supplied": supplied_stamps,
            "chi_estimated": estimated_stamps,
            "response": {},
            "receipt": None,
        }

        reservation.broadcast_started = True
        try:
            data = await self._retry_broadcast(lambda: self._broadcast_once(mode, prepared_tx))
        except TransportError as exc:
            if not wait_for_tx:
                raise
            await self._recover_by_local_hash(result, exc, prepared_tx.tx_hash, wait)
            return TransactionSubmission.from_dict(result)

        result["response"] = data
        self._apply_broadcast_outcome(result, data, mode, prepared_tx.tx_hash)
        if wait_for_tx and self._awaits_receipt(result, data, mode):
            result["receipt"] = await wait(result["tx_hash"])
            result["finalized"] = True
            if self._duplicate_tx_log(data) is not None:
                result["accepted"] = True
        return TransactionSubmission.from_dict(result)

    async def _automatic_chi(
        self, contract: str, function: str, kwargs: dict, nonce: int
    ) -> tuple[int, int]:
        """The simulated chi of the signed envelope and the chi to supply
        (``chi_to_supply``), for a call whose simulation succeeds."""
        estimate = await self.estimate_chi(contract, function, kwargs, nonce=nonce)
        _require_executed(estimate["simulation"])
        return estimate["estimated"], chi_to_supply(estimate["estimated"])

    def _submission_settings(
        self,
        mode: str | None,
        wait_for_tx: bool | None,
        timeout_seconds: float | None,
        poll_interval_seconds: float | None,
    ) -> tuple[str, bool, dict[str, float]]:
        """Resolve per-call submission options against the client config."""
        submission = self.config.submission
        mode = mode or submission.mode
        if mode not in {"async", "checktx", "commit"}:
            raise ValueError("mode must be one of: 'async', 'checktx', 'commit'")
        wait_options = {
            "timeout_seconds": submission.timeout_seconds,
            "poll_interval_seconds": submission.poll_interval_seconds,
        }
        if timeout_seconds is not None:
            wait_options["timeout_seconds"] = timeout_seconds
        if poll_interval_seconds is not None:
            wait_options["poll_interval_seconds"] = poll_interval_seconds
        if wait_for_tx is None:
            wait_for_tx = submission.wait_for_tx
        return mode, wait_for_tx, wait_options

    @staticmethod
    async def _recover_by_local_hash(
        result: dict[str, Any],
        exc: TransportError,
        local_tx_hash: str,
        wait: Callable[[str], Awaitable[TransactionReceipt]],
    ) -> None:
        """Settle a lost broadcast response from the receipt for the local hash."""
        try:
            receipt = await wait(local_tx_hash)
        except Exception as recovery_exc:
            raise exc from recovery_exc
        result.update(
            submitted=True,
            accepted=True,
            finalized=True,
            message="broadcast response unavailable; transaction finalized by local hash",
            tx_hash=local_tx_hash,
            response={"error": {"message": str(exc), "type": type(exc).__name__}},
            receipt=receipt,
        )

    async def _broadcast_once(
        self, mode: str, prepared_tx: tr.PreparedTransaction
    ) -> dict[str, Any]:
        broadcaster = {
            "async": tr.broadcast_tx_nowait_async,
            "commit": tr.broadcast_tx_commit_async,
        }.get(mode, tr.broadcast_tx_wait_async)
        return await broadcaster(self.node_url, prepared_tx, session=self.session)

    def _awaits_receipt(self, result: dict[str, Any], data: dict[str, Any], mode: str) -> bool:
        """A receipt can settle duplicates and async/CheckTx admissions, not commits."""
        if result["tx_hash"] is None:
            return False
        if self._duplicate_tx_log(data) is not None:
            return True
        return result["submitted"] and mode != "commit" and result["accepted"] is not False

    def _apply_broadcast_outcome(
        self,
        result: dict[str, Any],
        data: dict[str, Any],
        mode: str,
        local_tx_hash: str,
    ) -> None:
        duplicate_log = self._duplicate_tx_log(data)
        if duplicate_log is not None:
            # The node cache holds these exact bytes, which proves neither
            # admission nor execution: report it unresolved unless a receipt
            # for the local hash settles it.
            result.update(submitted=True, accepted=None, message=duplicate_log)
            result["tx_hash"] = data.get("result", {}).get("hash") or local_tx_hash
            return
        if "error" in data:
            result["message"] = data["error"].get("data") or data["error"].get("message")
            return

        response = data.get("result", {})
        result["submitted"] = True
        result["tx_hash"] = response.get("hash") or local_tx_hash
        self._apply_admission_outcome(result, response, mode)

    @classmethod
    def _apply_admission_outcome(
        cls, result: dict[str, Any], response: dict[str, Any], mode: str
    ) -> None:
        """Record what the node's answer for ``mode`` proves about the transaction."""
        if mode == "commit":
            cls._apply_commit_outcome(result, response)
        elif mode == "async":
            result["accepted"] = None
        else:
            result["accepted"] = response.get("code", 1) == 0
            if not result["accepted"]:
                result["message"] = response.get("log") or "CheckTx failed"

    @staticmethod
    def _apply_commit_outcome(result: dict[str, Any], response: dict[str, Any]) -> None:
        check_tx = response.get("check_tx", {})
        deliver_tx = response.get("deliver_tx") or response.get("tx_result") or {}
        accepted = check_tx.get("code", 1) == 0
        finalized = accepted and _executed_in_block(response, deliver_tx)
        result.update(accepted=accepted, finalized=finalized)
        if not accepted:
            result["message"] = check_tx.get("log") or "CheckTx failed"
        elif not finalized:
            result["message"] = deliver_tx.get("log") or "Transaction was not finalized"

    async def send(
        self,
        amount: int | str | Decimal | ContractingDecimal,
        to_address: str,
        token: str = "currency",
        chi: int | None = None,
        mode: Literal["async", "checktx", "commit"] | None = None,
        wait_for_tx: bool | None = None,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
    ) -> TransactionSubmission:
        """Send a token to a given address."""
        return await self.send_tx(
            token,
            "transfer",
            {"amount": self._coerce_amount(amount), "to": to_address},
            chi=chi,
            mode=mode,
            wait_for_tx=wait_for_tx,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )

    async def simulate(self, contract: str, function: str, kwargs: dict) -> dict:
        payload = {
            "contract": contract,
            "function": function,
            "kwargs": kwargs,
            "sender": self.wallet.public_key,
        }
        return await self._retry_read(
            lambda: tr.simulate_tx_async(
                self.node_url,
                payload,
                vm_profile=self.config.vm_profile,
                session=self.session,
            )
        )

    async def call(self, contract: str, function: str, kwargs: dict) -> Any:
        simulation = _require_executed(await self.simulate(contract, function, kwargs))
        result = simulation.get("result")
        if self.config.vm_profile == "xian_vm_v2" or not isinstance(result, str):
            return result
        if result.startswith("0x"):
            return result
        try:
            return ast.literal_eval(result)
        except (SyntaxError, ValueError):
            normalized = self._decode_simulation_result_string(result)
            if normalized is not None:
                return normalized
            decoded = self._decode_abci_value(result, None)
            if decoded is None and result != "None":
                return result
            return decoded

    async def get_state(
        self,
        contract: str,
        variable: str,
        *keys: object,
    ) -> None | int | ContractingDecimal | dict | list | str:
        """Retrieve contract state and decode it."""
        path = f"/get/{contract}.{variable}"
        if keys:
            path = f"{path}:{':'.join(str(key) for key in keys)}"
        return await self._abci_query_value(path)

    async def get_contract_source(self, contract: str) -> None | str:
        """Retrieve the canonical contract source for a contract."""
        response = await tr.abci_query_async(
            self.node_url,
            f"/contract_source/{contract}",
            session=self.session,
        )
        byte_string = response["result"]["response"]["value"]

        if byte_string is None or byte_string == "AA==":
            return None

        return tr.decode_str(byte_string)

    async def get_contract_ir(self, contract: str) -> None | str:
        """Retrieve the Xian VM IR for a contract."""
        response = await tr.abci_query_async(
            self.node_url,
            f"/contract_ir/{contract}",
            session=self.session,
        )
        byte_string = response["result"]["response"]["value"]

        if byte_string is None or byte_string == "AA==":
            return None

        return tr.decode_str(byte_string)

    async def get_approved_amount(
        self,
        contract: str,
        address: str = None,
        token: str = "currency",
    ) -> int | ContractingDecimal:
        """Retrieve approved token amount for a contract."""
        address = address if address else self.wallet.public_key

        value = await self.get_state(token, "approvals", address, contract)
        return 0 if value is None else value

    async def approve(
        self,
        contract: str,
        token: str = "currency",
        amount: int | str | Decimal | ContractingDecimal = 999999999999,
        chi: int | None = None,
        mode: Literal["async", "checktx", "commit"] | None = None,
        wait_for_tx: bool | None = None,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
    ) -> TransactionSubmission:
        """Approve a contract to spend a token amount."""
        return await self.send_tx(
            token,
            "approve",
            {"amount": self._coerce_amount(amount), "to": contract},
            chi=chi,
            mode=mode,
            wait_for_tx=wait_for_tx,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )

    async def submit_contract(
        self,
        name: str,
        code: str,
        args: dict = None,
        chi: int | None = None,
        mode: Literal["async", "checktx", "commit"] | None = None,
        wait_for_tx: bool | None = None,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
        nonce: int = None,
    ) -> TransactionSubmission:
        """Submit a contract to the network."""
        kwargs: dict[str, Any] = {"name": name}
        if not isinstance(code, str) or code == "":
            raise TypeError("code must be a non-empty string")
        if args:
            kwargs["constructor_args"] = args
        kwargs["code"] = code

        return await self.send_tx(
            "submission",
            "submit_contract",
            kwargs,
            chi=chi,
            nonce=nonce,
            mode=mode,
            wait_for_tx=wait_for_tx,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )

    async def deploy_contract(
        self,
        name: str,
        source: str,
        args: dict = None,
        chi: int | None = None,
        mode: Literal["async", "checktx", "commit"] | None = None,
        wait_for_tx: bool | None = None,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
        nonce: int = None,
    ) -> TransactionSubmission:
        """Submit contract source for node-side compilation and deployment."""
        return await self.submit_contract(
            name,
            source,
            args=args,
            chi=chi,
            nonce=nonce,
            mode=mode,
            wait_for_tx=wait_for_tx,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )

    async def get_nodes(self) -> list[str]:
        """Retrieve the peer IPs from the network."""
        response = await self._retry_read(
            lambda: tr.request_json_async(
                "POST",
                f"{self.node_url}/net_info",
                session=self.session,
                raise_for_status=True,
            )
        )
        peers = response["result"]["peers"]
        return [peer["remote_ip"] for peer in peers]

    async def get_genesis(self) -> dict[str, Any]:
        """Retrieve genesis info from the network."""
        return await self._retry_read(
            lambda: tr.request_json_async(
                "POST",
                f"{self.node_url}/genesis",
                session=self.session,
                raise_for_status=True,
            )
        )

    async def get_chain_id(self) -> str:
        """Retrieve the chain id the node runs (``/status`` ``node_info.network``).

        ``/genesis`` would also carry it, but CometBFT refuses that document
        above 16 MiB, which a genesis with migrated balances can reach.
        """
        status = await self.get_node_status()
        if not status.network:
            raise RpcError("node status did not include node_info.network", details=status.raw)
        return status.network

    async def get_node_status(self) -> NodeStatus:
        payload = await self._retry_read(
            lambda: tr.request_json_async(
                "GET",
                f"{self.node_url}/status",
                session=self.session,
                raise_for_status=True,
            )
        )
        if not isinstance(payload, dict):
            raise XianException("Unexpected node status payload")
        return NodeStatus.from_status_response(payload)

    async def get_perf_status(self) -> PerformanceStatus:
        payload = await self._abci_query_value("/perf_status")
        if not isinstance(payload, dict):
            raise XianException("Unexpected perf status payload")
        return PerformanceStatus.from_dict(payload)

    async def get_bds_status(self) -> BdsStatus:
        payload = await self._abci_query_value("/bds_status")
        if not isinstance(payload, dict):
            raise XianException("Unexpected BDS status payload")
        return BdsStatus.from_dict(payload)

    async def get_developer_rewards(self, recipient_key: str) -> DeveloperRewardSummary:
        payload = await self._abci_query_value(f"/developer_rewards/{recipient_key}")
        if not isinstance(payload, dict):
            raise XianException("Unexpected developer rewards payload")
        return DeveloperRewardSummary.from_dict(payload)

    async def get_token_balances(
        self,
        address: str | None = None,
        *,
        limit: int = 100,
        offset: int = 0,
        include_zero: bool = False,
    ) -> TokenBalancePage:
        address = address or self.wallet.public_key
        path = f"/token_balances/{address}/limit={limit}/offset={offset}"
        if include_zero:
            path = f"{path}/include_zero=true"
        payload = await self._abci_query_value(path)
        if not isinstance(payload, dict):
            raise XianException("Unexpected token balances payload")
        return TokenBalancePage.from_dict(payload)

    async def get_token_contracts(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> TokenContractPage:
        payload = await self._abci_query_value(f"/token_contracts/limit={limit}/offset={offset}")
        if not isinstance(payload, dict):
            raise XianException("Unexpected token contracts payload")
        return TokenContractPage.from_dict(payload)

    async def list_blocks(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[IndexedBlock]:
        payload = await self._abci_query_value(f"/blocks/limit={limit}/offset={offset}")
        if not isinstance(payload, list):
            raise XianException("Unexpected block list payload")
        return [IndexedBlock.from_dict(item) for item in payload]

    async def get_block(self, height: int) -> IndexedBlock | None:
        try:
            payload = await self._abci_query_value(f"/block/{height}")
        except AbciError as exc:
            if self._is_unknown_query_path_error(exc):
                return await self._get_live_block(height)
            raise
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise XianException("Unexpected block payload")
        return IndexedBlock.from_dict(payload)

    async def get_block_by_hash(self, block_hash: str) -> IndexedBlock | None:
        try:
            payload = await self._abci_query_value(f"/block_by_hash/{block_hash}")
        except AbciError as exc:
            if self._is_unknown_query_path_error(exc):
                return await self._get_live_block_by_hash(block_hash)
            raise
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise XianException("Unexpected block payload")
        return IndexedBlock.from_dict(payload)

    async def get_indexed_tx(self, tx_hash: str) -> IndexedTransaction | None:
        payload = await self._abci_query_value(f"/tx/{tx_hash}")
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise XianException("Unexpected indexed transaction payload")
        return IndexedTransaction.from_dict(payload)

    async def list_txs_for_block(
        self,
        block_ref: str | int,
    ) -> list[IndexedTransaction]:
        payload = await self._abci_query_value(f"/txs_for_block/{block_ref}")
        if not isinstance(payload, list):
            raise XianException("Unexpected block transaction list payload")
        return [IndexedTransaction.from_dict(item) for item in payload]

    async def list_txs_by_sender(
        self,
        sender: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[IndexedTransaction]:
        payload = await self._abci_query_value(
            f"/txs_by_sender/{sender}/limit={limit}/offset={offset}"
        )
        if not isinstance(payload, list):
            raise XianException("Unexpected sender transaction list payload")
        return [IndexedTransaction.from_dict(item) for item in payload]

    async def list_txs_by_contract(
        self,
        contract: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[IndexedTransaction]:
        payload = await self._abci_query_value(
            f"/txs_by_contract/{contract}/limit={limit}/offset={offset}"
        )
        if not isinstance(payload, list):
            raise XianException("Unexpected contract transaction list payload")
        return [IndexedTransaction.from_dict(item) for item in payload]

    async def get_events_for_tx(self, tx_hash: str) -> list[IndexedEvent]:
        payload: Any = None
        try:
            payload = await self._abci_query_value(f"/events_for_tx/{tx_hash}")
        except XianException:
            payload = None

        if isinstance(payload, list):
            return [IndexedEvent.from_dict(item) for item in payload]

        fallback_events = await self._graphql_get_events_for_tx(tx_hash)
        if fallback_events:
            return fallback_events
        if payload is None:
            return []
        raise XianException("Unexpected event list payload")

    async def list_shielded_output_tags(
        self,
        tag_value: str,
        *,
        kind: str = "sync_hint",
        limit: int = 100,
        offset: int = 0,
        after_id: int | None = None,
    ) -> list[ShieldedOutputTag]:
        path = f"/shielded_output_tags/{tag_value}/limit={limit}/kind={kind}"
        if after_id is not None:
            path = f"{path}/after_id={after_id}"
        else:
            path = f"{path}/offset={offset}"

        payload = await self._abci_query_value(path)
        if not isinstance(payload, dict):
            raise XianException("Unexpected shielded output tag payload")

        items = payload.get("items")
        if not isinstance(items, list):
            raise XianException("Unexpected shielded output tag item list")
        return [ShieldedOutputTag.from_dict(item) for item in items]

    async def list_shielded_wallet_history(
        self,
        tag_value: str,
        *,
        kind: str = "sync_hint",
        limit: int = 100,
        after_note_index: int = 0,
    ) -> list[ShieldedWalletHistoryEntry]:
        path = (
            f"/shielded_wallet_history/{tag_value}/limit={limit}/kind={kind}"
            f"/after_note_index={after_note_index}"
        )
        payload = await self._abci_query_value(path)
        if not isinstance(payload, dict):
            raise XianException("Unexpected shielded wallet history payload")

        items = payload.get("items")
        if not isinstance(items, list):
            raise XianException("Unexpected shielded wallet history item list")
        return [ShieldedWalletHistoryEntry.from_dict(item) for item in items]

    async def list_events(
        self,
        contract: str,
        event: str,
        *,
        limit: int = 100,
        offset: int = 0,
        after_id: int | None = None,
    ) -> list[IndexedEvent]:
        path = f"/events/{contract}/{event}/limit={limit}"
        if after_id is not None:
            path = f"{path}/after_id={after_id}"
        else:
            path = f"{path}/offset={offset}"

        payload: Any = None
        try:
            payload = await self._abci_query_value(path)
        except XianException:
            payload = None

        if isinstance(payload, list):
            return [IndexedEvent.from_dict(item) for item in payload]

        fallback_events = await self._graphql_list_events(
            contract,
            event,
            limit=limit,
            offset=offset,
            after_id=after_id,
        )
        if fallback_events:
            return fallback_events
        if payload is None:
            return []
        raise XianException("Unexpected event list payload")

    async def get_dex_market_history(
        self,
        token_a: str,
        token_b: str,
        *,
        first: int = 50,
        after: str | None = None,
        start: str | None = None,
        end: str | None = None,
        interval_seconds: int = 60,
        candle_limit: int = 100,
        candle_before: str | None = None,
    ) -> DexMarketHistory | None:
        """Resolve either token order and fetch indexed pool fills and OHLCV in one request."""
        result = await self._graphql_query(
            MARKET_HISTORY_QUERY,
            variables={
                "tokenA": token_a,
                "tokenB": token_b,
                "first": first,
                "after": after,
                "start": start,
                "end": end,
                "interval": interval_seconds,
                "size": candle_limit,
                "before": candle_before,
            },
        )
        market = result["dexMarket"]
        return None if market is None else DexMarketHistory.from_graphql(market)

    async def list_dex_candles(
        self,
        market_id: int | str,
        *,
        source: str | None = None,
        contract: str | None = None,
        interval: int | str = "1m",
        limit: int = 100,
        offset: int = 0,
        start: datetime | int | float | str | None = None,
        end: datetime | int | float | str | None = None,
    ) -> list[DexCandle]:
        page = await self.get_dex_candle_page(
            market_id,
            source=source,
            contract=contract,
            interval=interval,
            limit=limit,
            offset=offset,
            start=start,
            end=end,
        )
        return page.items

    async def get_dex_candle_page(
        self,
        market_id: int | str,
        *,
        source: str | None = None,
        contract: str | None = None,
        interval: int | str = "1m",
        limit: int = 100,
        offset: int = 0,
        start: datetime | int | float | str | None = None,
        end: datetime | int | float | str | None = None,
    ) -> DexCandlePage:
        """Get OHLCV. Pass next_before as end to page backward. Offset must be zero."""
        if offset != 0:
            raise ValueError(
                "Candle queries accept only offset=0. Pass next_before as end instead."
            )
        path_parts = [
            f"dex_candles/{market_id}",
            f"interval={interval}",
            f"limit={limit}",
        ]
        if source is not None:
            path_parts.append(f"source={source}")
        if contract is not None:
            path_parts.append(f"contract={contract}")
        start_value = self._timestamp_path_param(start)
        end_value = self._timestamp_path_param(end)
        if start_value is not None:
            path_parts.append(f"start={start_value}")
        if end_value is not None:
            path_parts.append(f"end={end_value}")

        payload = await self._abci_query_value("/" + "/".join(path_parts))
        if not isinstance(payload, dict):
            raise XianException("Unexpected DEX candle payload")
        items = payload.get("items")
        if not isinstance(items, list):
            raise XianException("Unexpected DEX candle item list")
        return DexCandlePage(
            items=[DexCandle.from_dict(item) for item in items if isinstance(item, dict)],
            indexed_height=payload.get("indexed_height"),
            next_before=payload.get("next_before"),
        )

    async def get_state_history(
        self,
        key: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[StateEntry]:
        payload = await self._abci_query_value(
            f"/state_history/{key}/limit={limit}/offset={offset}"
        )
        if not isinstance(payload, list):
            raise XianException("Unexpected state history payload")
        return [StateEntry.from_dict(item) for item in payload]

    async def get_state_for_tx(self, tx_hash: str) -> list[StateEntry]:
        payload = await self._abci_query_value(f"/state_for_tx/{tx_hash}")
        if not isinstance(payload, list):
            raise XianException("Unexpected state-for-tx payload")
        return [StateEntry.from_dict(item) for item in payload]

    async def get_state_for_block(
        self,
        block_ref: str | int,
    ) -> list[StateEntry]:
        payload = await self._abci_query_value(f"/state_for_block/{block_ref}")
        if not isinstance(payload, list):
            raise XianException("Unexpected state-for-block payload")
        return [StateEntry.from_dict(item) for item in payload]

    def contract(self, name: str) -> AsyncContractClient:
        return AsyncContractClient(self, name)

    def token(self, name: str = "currency") -> AsyncTokenClient:
        return AsyncTokenClient(self, name)

    def events(self, contract: str, event: str) -> AsyncEventClient:
        return AsyncEventClient(self, contract, event)

    def state_key(
        self,
        contract: str,
        variable: str,
        *keys: str,
    ) -> AsyncStateKeyClient:
        return AsyncStateKeyClient(self, contract, variable, tuple(keys))

    async def _get_latest_block_height(self) -> int:
        status = await self.get_node_status()
        if status.latest_block_height is None:
            raise XianException("Node status did not include latest_block_height")
        return status.latest_block_height

    @staticmethod
    def _is_unknown_query_path_error(exc: AbciError) -> bool:
        return "Unknown query path" in str(exc)

    @staticmethod
    def _indexed_block_from_live_payload(payload: dict) -> IndexedBlock | None:
        result = payload.get("result", {})
        block = result.get("block")
        if not isinstance(block, dict):
            return None

        header = block.get("header", {})
        block_data = block.get("data", {})
        raw_height = header.get("height")
        try:
            block_height = int(raw_height) if raw_height is not None else None
        except (TypeError, ValueError):
            block_height = None

        txs = block_data.get("txs") or []
        return IndexedBlock(
            height=block_height,
            block_hash=result.get("block_id", {}).get("hash"),
            tx_count=len(txs),
            app_hash=header.get("app_hash"),
            block_time_iso=header.get("time"),
            raw=payload,
        )

    async def _get_live_block(self, height: int) -> IndexedBlock | None:
        payload = await self._retry_read(
            lambda: tr.request_json_async(
                "GET",
                f"{self.node_url}/block?height={height}",
                session=self.session,
                raise_for_status=True,
            )
        )
        if not isinstance(payload, dict):
            raise XianException("Unexpected live block payload")

        return self._indexed_block_from_live_payload(payload)

    async def _get_live_block_by_hash(self, block_hash: str) -> IndexedBlock | None:
        normalized_hash = block_hash if block_hash.startswith("0x") else f"0x{block_hash}"
        payload = await self._retry_read(
            lambda: tr.request_json_async(
                "GET",
                f"{self.node_url}/block_by_hash?hash={normalized_hash}",
                session=self.session,
                raise_for_status=True,
            )
        )
        if not isinstance(payload, dict):
            raise XianException("Unexpected live block payload")

        return self._indexed_block_from_live_payload(payload)

    async def _receive_ws_json(
        self,
        ws: aiohttp.ClientWebSocketResponse,
    ) -> dict[str, Any]:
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
                    "CometBFT websocket error",
                    cause=ws.exception(),
                )
            if msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
            ):
                raise TransportError("CometBFT websocket closed")

    async def _subscribe_cometbft_txs(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        *,
        contract: str,
        event: str,
    ) -> list[dict[str, Any]]:
        subscription_id = "xian-py-watch-events"
        query = _build_cometbft_event_query(contract, event)
        buffered: list[dict[str, Any]] = []
        await ws.send_json(
            {
                "jsonrpc": "2.0",
                "method": "subscribe",
                "id": subscription_id,
                "params": {"query": query},
            }
        )

        while True:
            payload = await self._receive_ws_json(ws)
            if "error" in payload:
                raise XianException(
                    payload.get("error", {}).get("message") or "CometBFT subscription failed",
                    details=payload,
                )
            if payload.get("id") == subscription_id:
                return buffered
            buffered.append(payload)

    @staticmethod
    def _match_indexed_event(
        candidates: list[IndexedEvent],
        live_event: LiveEvent,
    ) -> IndexedEvent | None:
        for item in candidates:
            if live_event.event_index is not None and item.event_index == live_event.event_index:
                return item
        for item in candidates:
            if (
                item.contract == live_event.contract
                and item.event == live_event.event
                and item.signer == live_event.signer
                and item.caller == live_event.caller
                and item.data == live_event.data
            ):
                return item
        return None

    async def _resolve_live_indexed_events(
        self,
        live_events: list[LiveEvent],
        *,
        poll_interval_seconds: float,
    ) -> list[IndexedEvent]:
        if not live_events:
            return []

        tx_hash = live_events[0].tx_hash
        if not tx_hash:
            raise XianException(
                "CometBFT websocket event missing tx_hash",
                details={"events": [event.raw for event in live_events]},
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(
            self.config.transport.read_timeout_seconds,
            1.0,
        )

        while True:
            indexed_events: list[IndexedEvent] = []
            try:
                indexed_events = await self.get_events_for_tx(tx_hash)
            except XianException:
                indexed_events = []

            resolved_events: list[IndexedEvent] = []
            missing = False
            for live_event in live_events:
                resolved = self._match_indexed_event(indexed_events, live_event)
                if resolved is None or resolved.id is None:
                    missing = True
                    break
                resolved_events.append(resolved)
            if not missing:
                return resolved_events

            remaining_seconds = deadline - loop.time()
            if remaining_seconds <= 0:
                raise XianException(
                    "CometBFT websocket events were not indexed before timeout",
                    details={"tx_hash": tx_hash},
                )
            await asyncio.sleep(
                min(
                    poll_interval_seconds,
                    remaining_seconds,
                    1.0,
                )
            )

    async def _watch_events_polling(
        self,
        contract: str,
        event: str,
        *,
        after_id: int | None = None,
        limit: int | None = None,
        poll_interval_seconds: float | None = None,
    ):
        if limit is None:
            limit = self.config.watcher.batch_limit
        if poll_interval_seconds is None:
            poll_interval_seconds = self.config.watcher.poll_interval_seconds
        if limit <= 0:
            raise ValueError("limit must be > 0")
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")

        cursor = after_id if after_id is not None else 0

        while True:
            events = await self.list_events(
                contract,
                event,
                limit=limit,
                after_id=cursor,
            )
            if not events:
                await asyncio.sleep(poll_interval_seconds)
                continue

            for item in events:
                if item.id is None:
                    raise XianException("Event watcher requires event IDs in indexed payloads")
                cursor = item.id
                yield item

    async def watch_blocks(
        self,
        *,
        start_height: int | None = None,
        poll_interval_seconds: float | None = None,
    ):
        if poll_interval_seconds is None:
            poll_interval_seconds = self.config.watcher.poll_interval_seconds
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")

        next_height = start_height
        if next_height is None:
            next_height = await self._get_latest_block_height() + 1

        while True:
            latest_height = await self._get_latest_block_height()
            emitted = False
            while next_height <= latest_height:
                block = await self._get_live_block(next_height)
                if block is None:
                    break
                emitted = True
                yield block
                next_height += 1

            if not emitted:
                await asyncio.sleep(poll_interval_seconds)

    async def watch_events(
        self,
        contract: str,
        event: str,
        *,
        after_id: int | None = None,
        limit: int | None = None,
        poll_interval_seconds: float | None = None,
    ):
        watcher = self.config.watcher
        if limit is None:
            limit = watcher.batch_limit
        if poll_interval_seconds is None:
            poll_interval_seconds = watcher.poll_interval_seconds
        if limit <= 0:
            raise ValueError("limit must be > 0")
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")

        mode = watcher.mode
        if mode == "poll":
            async for item in self._watch_events_polling(
                contract,
                event,
                after_id=after_id,
                limit=limit,
                poll_interval_seconds=poll_interval_seconds,
            ):
                yield item
            return

        ws_url = self._resolve_cometbft_ws_url()
        cursor = after_id if after_id is not None else 0
        websocket_started = False

        while True:
            try:
                async with self.session.ws_connect(
                    ws_url,
                    heartbeat=watcher.websocket_heartbeat_seconds,
                    receive_timeout=None,
                ) as ws:
                    buffered = await self._subscribe_cometbft_txs(
                        ws,
                        contract=contract,
                        event=event,
                    )
                    websocket_started = True

                    while True:
                        pending = await self.list_events(
                            contract,
                            event,
                            limit=limit,
                            after_id=cursor,
                        )
                        if not pending:
                            break
                        for item in pending:
                            if item.id is None:
                                raise XianException(
                                    "Event watcher requires event IDs in indexed payloads"
                                )
                            cursor = item.id
                            yield item

                    while True:
                        payload = buffered.pop(0) if buffered else await self._receive_ws_json(ws)

                        live_events = _extract_matching_live_events(
                            payload,
                            vm_profile=self.config.vm_profile,
                            contract=contract,
                            event=event,
                        )
                        if not live_events:
                            continue

                        resolved_events = await self._resolve_live_indexed_events(
                            live_events,
                            poll_interval_seconds=poll_interval_seconds,
                        )
                        for resolved in resolved_events:
                            if resolved.id is None or resolved.id <= cursor:
                                continue
                            cursor = resolved.id
                            yield resolved
            except asyncio.CancelledError:
                raise
            except Exception:
                if not websocket_started and mode == "auto":
                    async for item in self._watch_events_polling(
                        contract,
                        event,
                        after_id=cursor,
                        limit=limit,
                        poll_interval_seconds=poll_interval_seconds,
                    ):
                        yield item
                    return
                await asyncio.sleep(poll_interval_seconds)

    async def watch_live_events(
        self,
        contract: str,
        event: str,
        *,
        poll_interval_seconds: float | None = None,
    ):
        watcher = self.config.watcher
        if poll_interval_seconds is None:
            poll_interval_seconds = watcher.poll_interval_seconds
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")

        ws_url = self._resolve_cometbft_ws_url()

        while True:
            try:
                async with self.session.ws_connect(
                    ws_url,
                    heartbeat=watcher.websocket_heartbeat_seconds,
                    receive_timeout=None,
                ) as ws:
                    buffered = await self._subscribe_cometbft_txs(
                        ws,
                        contract=contract,
                        event=event,
                    )

                    while True:
                        payload = buffered.pop(0) if buffered else await self._receive_ws_json(ws)
                        live_events = _extract_matching_live_events(
                            payload,
                            vm_profile=self.config.vm_profile,
                            contract=contract,
                            event=event,
                        )
                        for live_event in live_events:
                            yield live_event
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(poll_interval_seconds)

    @staticmethod
    def _timestamp_path_param(value: datetime | int | float | str | None) -> str | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            timestamp = value.astimezone(timezone.utc)
            if timestamp.microsecond:
                return timestamp.isoformat().removesuffix("+00:00") + "Z"
            return str(int(timestamp.timestamp()))
        if isinstance(value, str):
            text = value.strip()
            if text.endswith("+00:00"):
                return f"{text[:-6]}Z"
            return text or None
        return str(value)

    def _coerce_amount(
        self,
        amount: int | float | str | Decimal | ContractingDecimal,
    ) -> int | ContractingDecimal:
        if self.config.vm_profile == "xian_vm_v2":
            if type(amount) is int:
                return amount
            return ContractingDecimal(canonical_fixed(amount))
        if isinstance(amount, ContractingDecimal):
            return amount
        if isinstance(amount, Decimal):
            return ContractingDecimal(str(amount))
        if isinstance(amount, int):
            return amount
        if isinstance(amount, float):
            if amount.is_integer():
                return int(amount)
            return ContractingDecimal(str(amount))
        if isinstance(amount, str):
            if amount.isdigit():
                return int(amount)
            return ContractingDecimal(amount)
        raise TypeError(f"Unsupported amount type: {type(amount)}")

    @staticmethod
    def _decode_simulation_result_string(result: str) -> Any | None:
        quoted_datetimes = _SIMULATION_DATETIME_RE.sub(
            lambda match: repr(match.group(1)),
            result,
        )
        if quoted_datetimes == result:
            return None

        try:
            return ast.literal_eval(quoted_datetimes)
        except (SyntaxError, ValueError):
            return None

    @staticmethod
    def _decode_abci_value(
        data: str,
        type_of_data: str | None,
    ) -> bool | int | ContractingDecimal | dict | list | str | None:
        if type_of_data == "int":
            try:
                return int(data)
            except (TypeError, ValueError):
                return XianAsync._decode_abci_value(data, None)
        if type_of_data == "bool":
            return data == "True"
        if type_of_data == "decimal":
            return ContractingDecimal(data)
        if type_of_data in {"dict", "list"}:
            return decode(data, vm_profile="xian_vm_v1")
        if type_of_data == "str":
            return data

        if data == "True":
            return True
        if data == "False":
            return False
        if data == "None":
            return None

        try:
            return decode(data, vm_profile="xian_vm_v1")
        except Exception:
            return data
