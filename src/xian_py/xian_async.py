import ast
import asyncio
import inspect
import json
import re
from base64 import b64decode
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Optional

import aiohttp
from xian_runtime_types.decimal import ContractingDecimal, canonical_fixed
from xian_runtime_types.encoding import decode, decode_wire_numbers, loads_wire_json

import xian_py.transaction as tr
from xian_py._async_helpers import (
    _extract_matching_live_events,
    _graphql_event_node_to_dict,
    _rpc_graphql_url,
    _rpc_ws_url,
    _validate_xian_wallet,
    receive_ws_json,
    subscribe_ws,
)
from xian_py.application_clients import (
    AsyncContractClient,
    AsyncEventClient,
    AsyncStateKeyClient,
    AsyncTokenClient,
)
from xian_py.chi import MAX_TX_CHI, chi_to_supply
from xian_py.config import (
    RetryEvent,
    XianClientConfig,
    validate_wait_timing,
    watch_batch_limit,
    watch_interval,
)
from xian_py.event_filters import EventFilters, build_event_query, event_fields
from xian_py.exception import (
    AbciError,
    ResponseTooLargeError,
    RpcError,
    SimulationError,
    TokenNotFoundError,
    TransportError,
    TxNotFoundError,
    XianException,
)
from xian_py.fees import FeePolicy, committed_fee_policy, fee_policy_from_simulation
from xian_py.markets import MARKET_HISTORY_QUERY, DexMarketHistory
from xian_py.models import (
    BdsStatus,
    DeveloperRewardSummary,
    DexCandle,
    DexCandlePage,
    IndexedBlock,
    IndexedEvent,
    IndexedEventPage,
    IndexedTransaction,
    LiveEvent,
    NodeStatus,
    PerformanceStatus,
    StateEntry,
    TokenBalancePage,
    TokenContractPage,
    TransactionReceipt,
    TransactionSubmission,
)
from xian_py.nonce import NonceState, Reservation
from xian_py.wallet import Wallet

_SIMULATION_DATETIME_RE = re.compile(
    r"(?<=:\s)(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)(?=[,}])"
)


_EVENT_FRAGMENT = """
fragment IndexedEventFields on Event {
  id: rowId
  txHash
  blockHeight
  txIndex
  eventIndex
  contract
  event
  signer
  caller
  dataIndexed
  data
  created: createdAt
}
"""


@dataclass
class _GraphQLBudget:
    """A paginated result shares one response limit across all reads."""

    remaining: int


def _graphql_event(edge: Any) -> IndexedEvent:
    node = edge.get("node") if isinstance(edge, dict) else None
    if not isinstance(node, dict):
        raise XianException("Unexpected GraphQL event payload")
    # PostGraphile can return BIGINT as decimal text. Never round a cursor.
    value = node.get("id")
    if type(value) is not int and not (
        isinstance(value, str) and value.isascii() and value.isdecimal()
    ):
        raise XianException("Invalid GraphQL event ID")
    return IndexedEvent.from_dict(_graphql_event_node_to_dict(node))


def _graphql_events(connection: Any, *, after_id: int | None) -> list[IndexedEvent]:
    edges = connection.get("edges") if isinstance(connection, dict) else None
    if not isinstance(edges, list):
        raise XianException("Unexpected GraphQL event payload")
    events = []
    previous = after_id
    for edge in edges:
        event = _graphql_event(edge)
        if event.id is None or event.id <= 0:
            raise XianException("Invalid GraphQL event ID")
        # These queries explicitly order by rowId. Resume only from a complete page.
        if previous is not None and (
            event.id <= previous if after_id is not None else event.id >= previous
        ):
            raise XianException("Unexpected GraphQL event order")
        previous = event.id
        events.append(event)
    return events


def _validate_event_cursor(after_id: int | None) -> None:
    if after_id is not None and type(after_id) is not int:
        raise ValueError("invalid event cursor")


def _event_page_items(rows: list, cursor: int | None, after_id: int | None) -> list[IndexedEvent]:
    # Forward scans use ID order. A newest-first query uses block coordinates instead.
    previous = after_id or 0
    items = []
    for row in rows:
        event_id = row.get("id") if isinstance(row, dict) else None
        if (
            type(event_id) is not int
            or event_id <= previous
            or (cursor is not None and event_id > cursor)
        ):
            raise RpcError("invalid event ID in the scanned range")
        items.append(IndexedEvent.from_dict(row))
        if after_id is not None:
            previous = event_id
    if after_id is None and len({item.id for item in items}) != len(items):
        raise RpcError("repeated event ID in the scanned range")
    return items


def _indexed_event_page(page: Any, after_id: int | None) -> IndexedEventPage:
    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
        raise RpcError("invalid indexed event page")
    cursor = page.get("scanned_id")
    if type(cursor) is not int or type(page.get("full")) is not bool:
        raise RpcError("invalid event page cursor")
    previous = after_id or 0
    if cursor < previous or (page["full"] and cursor == previous):
        raise RpcError("event page cursor did not advance")
    return IndexedEventPage(
        _event_page_items(page["items"], cursor, after_id), cursor, page["full"]
    )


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


def _settle_nonce_reservation(
    state: NonceState, reservation: Reservation, result: TransactionSubmission
) -> None:
    """Release a refused nonce; keep an uncertain broadcast's nonce reserved."""
    if result.finalized:
        return
    if not result.submitted or result.admission == "rejected":
        state.release(reservation)
    elif result.admission == "unknown":
        state.quarantine(reservation)


def _failure_message(execution: Any, tx_result: dict[str, Any]) -> Any:
    """What a failed receipt reports: the execution's result or error, the
    raw execution data, or the node's log."""
    if isinstance(execution, dict):
        return execution.get("result") or execution.get("error") or execution
    if execution not in (None, ""):
        return execution
    return tx_result.get("log") or "Transaction failed"


def _tx_lookup_error(tx_hash: str, error: dict[str, Any]) -> Exception:
    """Distinguish a missing transaction from a node error."""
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
            lambda: tr.get_nonce_async(
                self.node_url,
                self.wallet.public_key,
                session=self.session,
                max_response_bytes=self.config.transport.max_response_bytes,
            )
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

    def _resolve_ws_url(self) -> str:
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
        budget: _GraphQLBudget | None = None,
    ) -> dict[str, Any]:
        if budget is None:
            budget = _GraphQLBudget(self.config.transport.max_response_bytes)

        async def do_request() -> dict[str, Any]:
            try:
                async with self.session.post(
                    self._resolve_bds_graphql_url(),
                    json={"query": query, "variables": variables},
                    headers={"Content-Type": "application/json"},
                ) as response:
                    if hasattr(response, "raise_for_status"):
                        response.raise_for_status()
                    body = await tr.read_limited_body(response, budget.remaining)
                    payload = json.loads(body)
                    budget.remaining -= len(body)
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
            edges { node { ...IndexedEventFields } }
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
                edges { node { ...IndexedEventFields } }
              }
            }
            """
            variables = {
                "contract": contract,
                "event": event,
                "limit": limit,
                "afterId": str(after_id),
            }

        data = await self._graphql_query(query + _EVENT_FRAGMENT, variables=variables)
        return _graphql_events(data.get("allEvents"), after_id=after_id)

    async def _graphql_get_events_for_tx(
        self,
        tx_hash: str,
    ) -> list[IndexedEvent]:
        query = """
        query EventsForTx($txHash: String!, $after: Cursor) {
          allEvents(
            first: 1000
            after: $after
            orderBy: ROW_ID_ASC
            filter: {txHash: {equalTo: $txHash}}
          ) {
            pageInfo { hasNextPage endCursor }
            edges { node { ...IndexedEventFields } }
          }
        }
        """
        query += _EVENT_FRAGMENT
        variables = {"txHash": tx_hash}
        budget = _GraphQLBudget(self.config.transport.max_response_bytes)
        seen: set[str] = set()
        events: list[IndexedEvent] = []
        while True:
            data = await self._graphql_query(query, variables=variables, budget=budget)
            connection = data.get("allEvents", {})
            events.extend(_graphql_events(connection, after_id=events[-1].id if events else 0))
            page = connection.get("pageInfo")
            if not isinstance(page, dict) or type(page.get("hasNextPage")) is not bool:
                raise XianException("Invalid GraphQL event page")
            if not page["hasNextPage"]:
                return events
            cursor = page.get("endCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise XianException("Invalid GraphQL event cursor")
            seen.add(cursor)
            variables = {"txHash": tx_hash, "after": cursor}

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

    async def _retry_broadcast(
        self, operation: Callable[[], Awaitable[dict[str, Any]]]
    ) -> tuple[dict[str, Any], TransportError | None]:
        retry = self.config.retry
        attempts = max(retry.max_attempts, 1)
        delay = max(retry.initial_delay_seconds, 0.0)
        lost_response = None

        for attempt in range(1, attempts + 1):
            try:
                return await operation(), lost_response
            except TransportError as exc:
                if not retry.retry_transport_errors or attempt >= attempts:
                    raise
                lost_response = exc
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
        if isinstance(exc, ResponseTooLargeError):
            return False
        if retry.retry_transport_errors and isinstance(exc, TransportError):
            return True
        if retry.retry_rpc_errors and isinstance(exc, RpcError):
            return True
        return False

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

    async def _abci_response(self, path: str) -> dict:
        data = await self._retry_read(
            lambda: tr.abci_query_async(
                self.node_url,
                path,
                session=self.session,
                max_response_bytes=self.config.transport.max_response_bytes,
            )
        )
        return data["result"]["response"]

    async def get_fee_policy(self) -> FeePolicy:
        """Read a matching committed fee policy and rate before or without simulation."""
        for _ in range(2):
            records = await asyncio.gather(
                self._abci_response("/get/__fee_policy"),
                self._abci_response("/get/chi_cost.S:value"),
            )
            policy = committed_fee_policy(*records)
            if policy is not None:
                return policy
        raise AbciError("Fee policy and chi rate changed heights during the read")

    async def _abci_query_value(self, path: str) -> Any:
        response = await self._abci_response(path)
        if path == "/get/_accounts.policy" or path.startswith("/get/_accounts.records:"):
            return self._registry_value(path, response)
        byte_string = response["value"]
        type_of_data = response.get("info")

        if byte_string is None or (byte_string == "AA==" and type_of_data != "str"):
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
                max_response_bytes=self.config.transport.max_response_bytes,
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
        """The balance of a token; an account without an entry has zero.

        Raises ``TokenNotFoundError`` when the contract does not exist or keeps no
        balances, and the error of the failed read when the balance is unknown.
        """
        address = address or self.wallet.public_key
        # A simulated sender sees its native balance after the fee reservation.
        if contract == "currency":
            balance = await self.get_state(contract, "balances", address)
            return 0 if balance is None else _balance_value(balance)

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
                max_response_bytes=self.config.transport.max_response_bytes,
            )
            balance = _require_executed(simulation)["result"]
            return 0 if balance is None else _balance_value(balance)
        except Exception as exc:
            balance = await self.get_state(contract, "balances", address)
            if balance is None:
                await self._require_stored_balances(contract, address, exc)
                return 0
            return _balance_value(balance)

    async def _require_stored_balances(self, contract: str, address: str, cause: Exception) -> None:
        """An absent entry is zero only for a token that has no ``balance_of``.

        With ``balance_of`` the failed read (``cause``) is the reason, for example
        a busy node."""
        methods = await self._abci_query_value(f"/contract_methods/{contract}") or {}
        if any(method["name"] == "balance_of" for method in methods.get("methods", [])):
            raise cause if isinstance(cause, XianException) else XianException(cause)
        variables = await self._abci_query_value(f"/contract_vars/{contract}") or {}
        if "balances" not in variables.get("hashes", []):
            raise TokenNotFoundError(
                f"{contract!r} has no balance for {address}. Is it the name of a token?"
            ) from None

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
                max_response_bytes=self.config.transport.max_response_bytes,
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
                max_response_bytes=self.config.transport.max_response_bytes,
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
            except BaseException:
                if reservation.nonce is not None:
                    if reservation.broadcast_started:
                        state.quarantine(reservation)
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
        if hasattr(wallet, "for_network"):
            wallet = await wallet.for_network(chain_id, self.get_state)
            if hasattr(self.wallet, "with_committed_policy"):
                self.wallet = wallet  # it knows the policy of its one network now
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
            "admission": "unknown",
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
            return await self._submit_prepared_transaction(
                prepared_tx, tx, result, wait if wait_for_tx else None
            )
        except XianException as exc:
            exc.details.update(nonce=reserved_nonce, tx_hash=prepared_tx.tx_hash)
            raise

    async def _submit_prepared_transaction(
        self,
        prepared_tx: tr.PreparedTransaction,
        tx: dict[str, Any],
        result: dict[str, Any],
        wait: Callable[[str], Awaitable[TransactionReceipt]] | None,
    ) -> TransactionSubmission:
        mode = result["mode"]
        try:
            data, lost_response = await self._retry_broadcast(
                lambda: self._broadcast_once(mode, prepared_tx)
            )
            result["response"] = data
            outcome = tr.classify_broadcast_response(data, mode=mode)
            result.update(
                submitted=outcome.submitted,
                admission=outcome.admission,
                message=outcome.message,
                tx_hash=outcome.tx_hash or (prepared_tx.tx_hash if outcome.submitted else None),
            )
            response = data.get("result")
            if mode == "commit" and not outcome.duplicate and isinstance(response, dict):
                self._apply_commit_outcome(result, response, tx, prepared_tx.tx_hash)
            refused = not outcome.submitted or outcome.admission == "rejected"
            if lost_response is not None and refused and not result["finalized"]:
                # The refusal describes only the retry. The earlier attempt may have landed.
                raise lost_response
            if outcome.admission == "rejected" and not result["finalized"]:
                await self._recognize_repeated(result, prepared_tx.tx_hash)
        except TransportError as exc:
            if wait is None:
                raise
            await self._recover_by_local_hash(result, exc, prepared_tx.tx_hash, wait)
            return TransactionSubmission.from_dict(result)

        if wait is not None and not refused and (mode != "commit" or outcome.duplicate):
            result.update(receipt=await wait(result["tx_hash"]), finalized=True)
        return TransactionSubmission.from_dict(result)

    async def _recognize_repeated(self, result: dict[str, Any], tx_hash: str) -> None:
        """Bytes that ran before are refused because their own nonce is used."""
        try:
            receipt = await self.get_tx(tx_hash)
        except XianException:
            return
        result.update(admission="unknown", finalized=True, message=receipt.message, receipt=receipt)

    async def _automatic_chi(
        self, contract: str, function: str, kwargs: dict, nonce: int
    ) -> tuple[int, int]:
        """The simulated chi of the signed envelope and the chi to supply
        (``chi_to_supply``), for a call whose simulation succeeds."""
        estimate = await self.estimate_chi(contract, function, kwargs, nonce=nonce)
        _require_executed(estimate["simulation"])
        policy = fee_policy_from_simulation(estimate["simulation"])
        cap = policy["max_tx_chi"] if policy is not None else MAX_TX_CHI
        return estimate["estimated"], chi_to_supply(
            estimate["estimated"], contract, function, max_tx_chi=cap
        )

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
        validate_wait_timing(wait_options["timeout_seconds"], wait_options["poll_interval_seconds"])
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
        return await broadcaster(
            self.node_url,
            prepared_tx,
            session=self.session,
            max_response_bytes=self.config.transport.max_response_bytes,
        )

    def _apply_commit_outcome(
        self, result: dict[str, Any], response: dict[str, Any], tx: dict[str, Any], local_hash: str
    ) -> None:
        raw_result = response.get("tx_result")
        tx_result = raw_result if isinstance(raw_result, dict) else {}
        if not tr.has_execution_outcome(response.get("height"), tx_result):
            if result["admission"] == "accepted":
                result["message"] = tx_result.get("log") or "Transaction was not finalized"
            return

        execution = tr.decode_execution_data(
            tx_result.get("data"), vm_profile=self.config.vm_profile
        )
        tx_hash = result["tx_hash"] or local_hash
        receipt = self._normalize_tx_lookup(
            {
                "result": {
                    "hash": tx_hash,
                    "height": response["height"],
                    "tx": tx,
                    "tx_result": {**tx_result, "data": execution},
                }
            }
        )
        result.update(
            submitted=True,
            finalized=True,
            tx_hash=tx_hash,
            receipt=receipt,
            message=receipt.message,
        )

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
        """Send a token to an account address or a deployed contract."""
        await self._require_recipient(to_address)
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

    async def _require_recipient(self, recipient: str) -> None:
        """A token contract accepts any text. What it sends elsewhere is lost."""
        if re.fullmatch(r"[0-9a-f]{64}", recipient):
            return
        if re.fullmatch(r"[a-z][a-z0-9_]*", recipient) and await self.get_contract_source(
            recipient
        ):
            return
        raise ValueError(
            f"invalid recipient {recipient!r}: expected 64 lowercase hex characters "
            "or the name of a deployed contract"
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
                max_response_bytes=self.config.transport.max_response_bytes,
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
            max_response_bytes=self.config.transport.max_response_bytes,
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
            max_response_bytes=self.config.transport.max_response_bytes,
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
                max_response_bytes=self.config.transport.max_response_bytes,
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
                max_response_bytes=self.config.transport.max_response_bytes,
                raise_for_status=True,
            )
        )

    async def get_chain_id(self) -> str:
        """Read the chain ID from the node status."""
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
                max_response_bytes=self.config.transport.max_response_bytes,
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
        # A complete option suffix keeps account segments such as /include_zero=true literal.
        if include_zero or "/" in address:
            path += f"/include_zero={'true' if include_zero else 'false'}"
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
        block = IndexedBlock.from_dict(payload)
        self._check_block_height(block.height, height)
        return block

    async def get_block_by_hash(self, block_hash: str) -> IndexedBlock | None:
        normalized_hash = block_hash.upper().removeprefix("0X")
        try:
            payload = await self._abci_query_value(f"/block_by_hash/{normalized_hash}")
        except AbciError as exc:
            if not self._is_unknown_query_path_error(exc):
                raise
            raise RpcError(
                "Block lookup by hash requires BDS on this node. Use block lookup by height.",
                cause=exc,
            ) from exc
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise XianException("Unexpected block payload")
        block = IndexedBlock.from_dict(payload)
        if (
            not isinstance(block.block_hash, str)
            or block.block_hash.upper().removeprefix("0X") != normalized_hash
        ):
            raise RpcError(
                "Node returned a different block hash than requested",
                details={"requested_hash": block_hash, "returned_hash": block.block_hash},
            )
        return block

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

    async def event_page(
        self,
        contract: str,
        event: str,
        *,
        filters: EventFilters | None = None,
        limit: int = 100,
        after_id: int | None = None,
    ) -> IndexedEventPage:
        """Scan one bounded BDS page. Without after_id, read the newest page."""
        _validate_event_cursor(after_id)
        if (
            type(limit) is not int
            or not 1 <= limit <= 1000
            or (after_id is not None and after_id < 0)
        ):
            raise ValueError("invalid event page limit or cursor")
        fields = event_fields(contract, event, filters)
        selector = json.dumps(
            [contract, event, fields], ensure_ascii=False, separators=(",", ":")
        ).encode()
        if len(selector) > 32768:
            raise ValueError("event selector exceeds 32 KiB")
        path = f"/event_page/{selector.hex()}/limit={limit}"
        if after_id is not None:
            path += f"/after_id={after_id}"
        # Never retry with an unfiltered endpoint on unsupported nodes.
        page = await self._abci_query_value(path)
        return _indexed_event_page(page, after_id)

    async def list_events(
        self,
        contract: str,
        event: str,
        *,
        limit: int = 100,
        offset: int = 0,
        after_id: int | None = None,
    ) -> list[IndexedEvent]:
        _validate_event_cursor(after_id)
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
            if after_id is not None:
                return _event_page_items(payload, None, after_id)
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

    @staticmethod
    def _is_unknown_query_path_error(exc: AbciError) -> bool:
        return "Unknown query path" in str(exc)

    @staticmethod
    def _finalized_hash(results: dict, height: int) -> str:
        # The block header commits to the previous height's state.
        if results.get("height") != str(height):
            raise RpcError(f"Missing or mismatched execution results for block {height}")
        try:
            digest = b64decode(results.get("app_hash"), validate=True)
        except (TypeError, ValueError) as exc:
            raise RpcError(f"Invalid application hash for block {height}") from exc
        if len(digest) != 32:
            raise RpcError(f"Invalid application hash for block {height}")
        return digest.hex().upper()

    @staticmethod
    def _check_block_height(returned: int | str | None, height: int) -> None:
        if str(returned) != str(height):
            raise RpcError(
                f"Node returned height {returned} for requested block {height}",
                details={"requested_height": height, "returned_height": returned},
            )

    @classmethod
    def _indexed_block_from_live_payload(cls, item: dict, height: int) -> IndexedBlock:
        block = item["block"]
        header = block["header"]
        cls._check_block_height(header["height"], height)
        return IndexedBlock(
            height=height,
            block_hash=item["block_id"]["hash"],
            tx_count=len(block["data"]["txs"]),
            app_hash=cls._finalized_hash(item["block_results"], height),
            block_time_iso=header.get("time"),
            raw={"result": item},
        )

    async def _get_live_block(self, height: int) -> IndexedBlock | None:
        payload = await self._retry_read(
            lambda: tr.request_json_async(
                "GET",
                f"{self.node_url}/committed_blocks?after_height={height - 1}&limit=1",
                session=self.session,
                max_response_bytes=self.config.transport.max_response_bytes,
                raise_for_status=True,
            )
        )
        try:
            blocks = payload["result"]["blocks"]
            if blocks == []:
                return None
            (item,) = blocks
            return self._indexed_block_from_live_payload(item, height)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise RpcError(f"Invalid committed block response for height {height}") from exc

    def _event_socket(self, ws_url: str):
        return self.session.ws_connect(
            ws_url,
            heartbeat=self.config.watcher.websocket_heartbeat_seconds,
            # A transaction event can exceed the 4 MiB that aiohttp accepts.
            max_msg_size=self.config.transport.max_response_bytes,
            receive_timeout=None,
        )

    async def _subscribe_txs(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        *,
        query: str,
    ) -> list[dict[str, Any]]:
        buffered: list[dict[str, Any]] = []
        await subscribe_ws(
            ws,
            subscription_id="xian-py-watch-events",
            query=query,
            timeout=self._timeout,
            on_early_message=buffered.append,
        )
        return buffered

    async def _watch_indexed_events(
        self,
        contract: str,
        event: str,
        *,
        after_id: int | None,
        limit: int,
        wait: Callable[[], Awaitable[None]] | None,
    ) -> AsyncIterator[IndexedEvent]:
        # A watch always reads forward, even before its first saved event.
        cursor = after_id or 0
        while True:
            events = await self.list_events(
                contract,
                event,
                limit=limit,
                after_id=cursor,
            )
            if not events:
                if wait is None:
                    return
                await wait()
                continue

            for item in events:
                if item.id is None:
                    raise XianException("Event watcher requires event IDs in indexed payloads")
                if item.id <= cursor:
                    raise XianException("Event watcher requires increasing indexed event IDs")
                cursor = item.id
                yield item

    async def watch_blocks(
        self,
        *,
        start_height: int | None = None,
        poll_interval_seconds: float | None = None,
    ):
        delay = watch_interval(poll_interval_seconds, self.config.watcher.poll_interval_seconds)

        next_height = start_height
        while True:
            status = await self.get_node_status()
            latest_height = status.latest_block_height
            if latest_height is None:
                raise XianException("Node status did not include latest_block_height")
            if next_height is None:
                next_height = latest_height + 1
            floor = status.earliest_block_height
            if floor is not None and next_height < floor:
                raise RpcError(
                    f"Block {next_height} is below the retained height {floor}. Use an archival node.",
                    details={"requested_height": next_height, "earliest_block_height": floor},
                )
            emitted = False
            while next_height <= latest_height:
                block = await self._get_live_block(next_height)
                if block is None:
                    break
                emitted = True
                yield block
                next_height += 1

            if not emitted:
                await asyncio.sleep(delay)

    @asynccontextmanager
    async def _indexed_wakeup(
        self, ws_url: str, query: str, delay: float
    ) -> AsyncIterator[Callable[[], Awaitable[None]]]:
        async with self._event_socket(ws_url) as ws:
            buffered = await self._subscribe_txs(ws, query=query)

            async def wait() -> None:
                if buffered:
                    buffered.clear()
                    return
                with suppress(TimeoutError):
                    async with asyncio.timeout(delay):
                        await receive_ws_json(ws)

            yield wait

    async def watch_events(
        self,
        contract: str,
        event: str,
        *,
        after_id: int | None = None,
        limit: int | None = None,
        poll_interval_seconds: float | None = None,
    ) -> AsyncIterator[IndexedEvent]:
        watcher = self.config.watcher
        limit = watch_batch_limit(limit, watcher.batch_limit)
        delay = watch_interval(poll_interval_seconds, watcher.poll_interval_seconds)
        _validate_event_cursor(after_id)
        cursor = after_id
        if watcher.mode != "poll":
            ws_url = self._resolve_ws_url()
            query = build_event_query(contract, event)
            websocket_started = False
            while True:
                try:
                    async with self._indexed_wakeup(ws_url, query, delay) as wait:
                        websocket_started = True
                        async for item in self._watch_indexed_events(
                            contract, event, after_id=cursor, limit=limit, wait=wait
                        ):
                            cursor = item.id
                            yield item
                except Exception:
                    if watcher.mode == "auto":
                        # Poll on startup failure. After a disconnect, drain the
                        # index from the last delivered ID before reconnecting.
                        if not websocket_started:
                            break
                        with suppress(AbciError, RpcError, TransportError):
                            async for item in self._watch_indexed_events(
                                contract, event, after_id=cursor, limit=limit, wait=None
                            ):
                                cursor = item.id
                                yield item
                    await asyncio.sleep(delay)

        async for item in self._watch_indexed_events(
            contract, event, after_id=cursor, limit=limit, wait=lambda: asyncio.sleep(delay)
        ):
            yield item

    async def watch_live_events(
        self,
        contract: str,
        event: str,
        *,
        filters: EventFilters | None = None,
        poll_interval_seconds: float | None = None,
    ) -> AsyncIterator[LiveEvent]:
        """Yield matching LogEvents from the native WebSocket without replay."""
        query = build_event_query(contract, event, filters)
        filtered = bool(filters)
        delay = watch_interval(poll_interval_seconds, self.config.watcher.poll_interval_seconds)

        ws_url = self._resolve_ws_url()

        while True:
            try:
                async with self._event_socket(ws_url) as ws:
                    buffered = await self._subscribe_txs(ws, query=query)

                    while True:
                        payload = buffered.pop(0) if buffered else await receive_ws_json(ws)
                        live_events = _extract_matching_live_events(
                            payload,
                            vm_profile=self.config.vm_profile,
                            filtered=filtered,
                            contract=contract,
                            event=event,
                        )
                        for live_event in live_events:
                            yield live_event
            except (asyncio.CancelledError, RpcError):
                raise
            except Exception:
                await asyncio.sleep(delay)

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
