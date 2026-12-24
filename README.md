# xian-py

`xian-py` is the Python SDK for talking to Xian nodes from applications,
workers, automation jobs, and operator tooling. It exposes a clean
sync / async client surface over the Malachite node's RPC
and WebSocket, indexed BDS queries, and reusable projector primitives for
building local read models.

The published PyPI package is `xian-tech-py`. The import package remains
`xian_py`.

## SDK Shape

```mermaid
flowchart LR
  App["Application or worker"] --> Sync["Xian sync client"]
  App --> Async["XianAsync client"]
  Sync --> RPC["Node RPC"]
  Async --> RPC
  Async --> WS["Node WebSocket RPC"]
  Sync --> BDS["Indexed BDS APIs"]
  Async --> BDS
  BDS --> Projector["EventProjector and cursors"]
  Wallet["Wallet"] --> Sync
  Wallet --> Async
```

## Quick Start

Install the SDK:

```bash
uv add xian-tech-py
```

Use a funded local account in `XIAN_PRIVATE_KEY` and a recipient public key in
`XIAN_RECIPIENT`. Read state and submit a transaction with the synchronous client:

```python
import os

from xian_py import Wallet, Xian

wallet = Wallet(private_key=os.environ["XIAN_PRIVATE_KEY"])

with Xian("http://127.0.0.1:26657", wallet=wallet) as client:
    balance = client.token().balance_of(wallet.public_key)
    submission = client.token().transfer(
        os.environ["XIAN_RECIPIENT"], 5, mode="checktx", wait_for_tx=True
    )
    print(balance, submission.receipt.success if submission.receipt else None)
```

Watch indexed events with the async client:

```python
import asyncio

from xian_py import XianAsync


async def main() -> None:
    async with XianAsync("http://127.0.0.1:26657") as client:
        async for event in client.token().transfers().watch(after_id=0):
            print(event.id, event.data)


asyncio.run(main())
```

For low-latency delivery without BDS-backed cursoring, use raw live websocket
events:

```python
import asyncio

from xian_py import XianAsync


async def main() -> None:
    async with XianAsync("http://127.0.0.1:26657") as client:
        async for event in client.token().transfers().watch_live():
            print(event.tx_hash, event.data)


asyncio.run(main())
```

Use `client.watch_live_events("currency", "Transfer", filters={"to": "bob"})`
or `client.token().transfers().watch_live(filters={"to": "bob"})` for incoming
transfers. The node checks up to three exact indexed fields on the same event.
Pass strings, booleans, integers or exact decimals. Both sync and async
iterators yield only the matching events and retain their receipt indexes.
Use BDS for replay after a disconnect.

The SDK derives the websocket endpoint from the RPC URL by default
(`http://127.0.0.1:26657` → `ws://127.0.0.1:26657/websocket`). Override with
`WatcherConfig(websocket_url="ws://rpc-host:26657/websocket")`.

`XianAsync` closes sessions it creates and leaves caller-supplied sessions open.
If a reused client creates its own session after `close()`, the next context
exit or `close()` call closes that session as well.

For visibility into transport retries, attach a callback to
`RetryPolicy(on_retry=...)`. The callback receives a typed `RetryEvent` with
the operation kind, attempt number, next backoff delay, and exception.

Optional extras:

```bash
uv add "xian-tech-py[app]"   # FastAPI examples
uv add "xian-tech-py[hybrid]"  # Ed25519 and ML-DSA-65 account custody
uv add "xian-tech-py[compile]" # Offline source-to-artifact utilities
uv add "xian-tech-py[eth]"   # Ethereum-style key helpers
uv add "xian-tech-py[hd]"    # Mnemonic account derivation
```

## Hybrid account custody

Install the `hybrid` extra. For a fresh account, generate a
`MasterAccountTransitionDraft.create(chain_id)` from `xian_py.account_master`.
The draft exposes the 64-character lowercase hex address at
`draft.active["sender"]`. Fund this address for the transition fee. Save
`draft.export_master_backup(password)` offline and reopen the saved bytes with
`draft.verify_master_backup(contents, password)` before signing. A master backup
contains both spending and recovery authority. Master files require encryption and a password of at least
12 characters.

Read the committed `_accounts.policy` for the transition fee and the address's
next nonce. Call `draft.sign(payload)` with contract `_accounts`, function
`create`, and kwargs `{"record": draft.active["record"]}`. Broadcast the returned
transaction and check that the committed record matches before spending. Pass
`HybridWallet(draft.active)` from `xian_py.hybrid` into the normal sync or async
client. A service can load only an encrypted active-role backup with
`xian_py.signers.load_signing_wallet`, binding its chain and expected address.

For a migration-enabled version-1 registry, construct
`MasterAccountTransitionDraft(chain_id, existing_sender, 0)` and sign `enroll`
with the existing seed. A version-2 registry accepts native creation and
requires hybrid authorization for every spend. To rotate or recover, construct
a draft with the same address and next committed epoch. Sign either operation with the
current recovery credential. Use the active wallet for native XIAN permits.
The wallet refuses legacy message signing.

```python
nonce = await client.get_state("currency", "permit_nonces", wallet.public_key) or 0
terms = dict(spender="con_exchange", amount="1.5", deadline=deadline, nonce=nonce)
proof = wallet.sign_permit(**terms)
kwargs = dict(owner=wallet.public_key, signature=proof, **terms)
```

Submit `kwargs` to `currency.permit` before the UTC deadline
(`YYYY-MM-DD HH:MM:SS`). The permit replaces the spender's allowance.
Nonce zero is the first permit for an owner. Read the next nonce after each
success. A nonempty signed `context` limits redemption to the named spender,
as in the [exact payment example](examples/x402_exact/README.md).

When a network moves a migrating account to strict policy, verify the current
registry record against the encrypted backup before selecting v2. The online
client performs that check on its configured RPC and remembers the strict
signer for the session. Offline signing uses
`wallet.with_committed_policy(policy, record)` with independently authenticated
inputs. The returned wallet can export its policy-bound credential with
`export_active_backup(password)`. Reopen and verify the new encrypted backup
before retiring its previous copy. A strict signer refuses to downgrade.

A new native active backup carries policy version 2. Ordinary v2 spends submit
the binary `XIAN\x01` tag, a 3,401-byte signature frame, and canonical V2 JSON
payload. Migration-network spends and all account transitions use the
ASCII-hex envelope. `prepare_transaction(signed).submitted_bytes` and
`.tx_hash` report the exact submitted bytes and hash. Both envelope formats
use the node's JSON-RPC endpoint. Persist `.json_bytes`
for exact replay. For offline use with an older unmarked active-role backup,
supply the trusted `policy_version=1` or `2` to the signer or loader. The
online client queries the committed policy for unmarked credentials. Admission
refusals do not cause retries in another format.

## SDK Cookbook

The examples below assume a running node at `http://127.0.0.1:26657`.
Use `xian-stack` or `xian-cli` to start a local node, then pass the same RPC
URL into the SDK.

Create or import a wallet:

```python
import os

from xian_py import Wallet
from xian_py.wallet import HDWallet

# Generate a fresh Ed25519 account.
wallet = Wallet()
print(wallet.public_key)

# Restore an existing account from a hex private key. Only an omitted key
# (None) generates one; an empty or malformed key raises ValueError.
wallet = Wallet(private_key=os.environ["XIAN_PRIVATE_KEY"])

# Generate a recovery phrase and its first account. Requires [hd].
hd = HDWallet()
derived_wallet = hd.get_wallet(account_index=0)

# Browser/mobile wallet recovery. Also requires [hd].
wallet = Wallet.from_mnemonic(os.environ["XIAN_RECOVERY_PHRASE"])
second_account = Wallet.from_mnemonic(
    os.environ["XIAN_RECOVERY_PHRASE"], account_index=1
)
```

`HDWallet(phrase).get_wallet(account_index=i)` and
`Wallet.from_mnemonic(phrase, account_index=i)` produce the same account as
the browser and mobile wallets. Both default to account index `0`. Recovery
requires the same phrase and index; indices are integers from `0` through
`4294967295`.

All Xian mnemonic accounts use SHA-256 of the BIP39 seed (empty passphrase),
`xian-wallet-seed-v2`, and the four-byte big-endian account index. Derivation
paths are not accepted by `HDWallet.get_wallet`; use `account_index` instead.

Inspect node and indexer health:

```python
from xian_py import Xian

with Xian("http://127.0.0.1:26657") as client:
    status = client.get_node_status()
    bds = client.get_bds_status()
    print(status.network, status.latest_block_height, status.catching_up)
    print(bds.indexed_height, bds.height_lag, bds.alerts)
```

Read state, simulate a call, and retrieve contract source:

```python
from xian_py import Xian

address = "bob"

with Xian("http://127.0.0.1:26657") as client:
    balance = client.token().balance_of(address)
    raw_balance = client.state_key("currency", "balances", address).get()
    simulated = client.contract("currency").simulate(
        "balance_of",
        address=address,
    )
    source = client.contract("currency").get_source()
    vm_ir = client.contract("currency").get_ir()
    print(balance, raw_balance, simulated["result"])
```

Estimate chi, submit a transaction, and wait for finality:

```python
import os

from xian_py import Wallet, Xian, chi_to_supply

wallet = Wallet(private_key=os.environ["XIAN_PRIVATE_KEY"])

with Xian("http://127.0.0.1:26657", wallet=wallet) as client:
    estimate = client.estimate_chi(
        "currency",
        "transfer",
        {"to": os.environ["XIAN_RECIPIENT"], "amount": 5},
    )
    submission = client.token().transfer(
        os.environ["XIAN_RECIPIENT"],
        5,
        chi=chi_to_supply(estimate["estimated"]),
        mode="checktx",
        wait_for_tx=True,
    )
    print(submission.tx_hash, submission.admission, submission.finalized)
    if submission.receipt:
        print(submission.receipt.success, submission.receipt.chi_used)
```

`admission` reports the observed CheckTx response as `"accepted"`,
`"rejected"`, or `"unknown"`. Async acknowledgments, duplicate notices,
and RPC refusals leave admission unknown. A refusal before CheckTx sets
`submitted=False`. A CheckTx rejection sets `admission="rejected"`.

`finalized` indicates inclusion in a committed block, including failed execution.
Read `receipt.success` for the execution outcome. The client gets the receipt
from the `commit` response or by polling with `wait_for_tx=True`.

`estimate_chi` returns the simulated `estimated` chi with the full
`simulation`. `chi_to_supply(estimated)` turns it into the chi to supply: the
estimate plus `CHI_ESTIMATE_MARGIN` (2 chi), never more than the chain's
per-transaction cap `MAX_TX_CHI` (200,000); an estimate above the cap raises
`TransactionError`. Automatic sends use the same rule, and an explicit `chi`
always wins unchanged. The margin covers a transaction that lands between
the estimate and execution and grows a stored value by a byte, which costs one
chi more; a paid transaction pays half of the chi it leaves unused, so the
margin costs at most one chi. Withdrawals from a validator (`undelegate`,
`unbond_self`) get `WITHDRAWAL_CHI_MARGIN` (20 chi) and `claim_unbond` gets
`CLAIM_UNBOND_CHI_MARGIN` (120 chi), because other withdrawals can change the
queue; pass the call, as in `chi_to_supply(estimated, contract, function)`. A
generous explicit `chi` pays half of its unused budget. A node without room for
a simulation is asked up to three more times.
If the state changes more than that (for example a pool moved or a recipient
was created), the transaction can still run out of chi and fails with
`Out of chi.`; estimate again and resubmit. Automatic sends simulate with
the nonce they sign with (`estimate_chi(..., nonce=n)`; its digits are bytes
the transaction pays for) and raise `SimulationError`, carrying the
simulation's error text, instead of submitting a call whose simulation
failed, which would fail on chain and pay its fee. xian-js uses the same rule.

When the node reports `tx already exists in mempool` in the `mempool`
codespace, the client returns
`submitted=True, admission="unknown"`. It uses the local transaction hash
when the RPC omits a usable hash. With `wait_for_tx=True`, a receipt for
that hash sets `finalized` and reports execution while admission stays unknown.
A sync/async broadcast the node refuses with a JSON-RPC error (for example
"transaction submission queue is full" or "consensus is catching up", sent
with HTTP 503) is reported as `submitted=False` and releases the automatic
nonce. The client keeps earlier admitted nonces allocated when it refreshes
after a refusal. A lost response or commit broadcast error keeps the nonce
reserved until the committed nonce reaches or passes it. Use the transaction
hash to confirm the original call's outcome. If a retry returned a CheckTx
rejection after an earlier response was lost, `admission` can report that
rejection alongside a receipt confirming execution of the original attempt.

Send with one client instance per key. Two clients or processes that make the
same call at the same moment can read the same nonce and sign the very same
transaction. The chain runs it once, and both calls report that one receipt.
Compare the transaction hashes when two equal payments must both happen.

If a broadcast response contains a hash that differs from the signed bytes,
the SDK raises `RpcError`. Look up the local hash in `details["tx_hash"]`
before sending again. A mismatched response leaves execution uncertain.

When broadcasting signed bytes through the low-level RPC helpers, use
`xian_py.transaction.classify_broadcast_response` to interpret a node's reply.
For example, after a sync broadcast the classifier identifies CheckTx evidence,
node refusals and duplicate submissions without a receipt lookup.

Deploy a contract from source:

```python
import os

from xian_py import Wallet, Xian

wallet = Wallet(private_key=os.environ["XIAN_PRIVATE_KEY"])
source = """
counter = Variable()

@construct
def seed():
    counter.set(0)

@export
def increment():
    counter.set(counter.get() + 1)
    return counter.get()
"""

with Xian("http://127.0.0.1:26657", wallet=wallet) as client:
    deployed = client.deploy_contract(
        "con_counter",
        source,
        mode="checktx",
        wait_for_tx=True,
    )
    result = client.contract("con_counter").send(
        "increment",
        mode="checktx",
        wait_for_tx=True,
    )
    print(deployed.tx_hash, result.tx_hash)
```

`deploy_contract` and `submit_contract` submit cleartext source. Nodes compile
submitted source and persist canonical IR, so normal deployment does not require
the `compile` extra. To inspect the same V2 profile offline, install
`xian-tech-py[compile]`, which adds the Rust compiler core
(`xian-tech-compiler-core`), and use its artifact API.

```python
import xian_compiler_core

artifact = xian_compiler_core.compile_contract_artifact("con_counter", source)
assert artifact["vm_profile"] == "xian_vm_v2"
```

To reproduce an archived V1 artifact, pass `vm_profile="xian_vm_v1"` to
`compile_contract_artifact`.

Use `get_node_status()` to inspect the Malachite version, signing telemetry,
and active validator information. Check `get_bds_status().index_ready` separately
from the node's sync state and the indexer's height lag.

`get_block(height)` falls back to retained committed history when BDS is
disabled. Both this path and `watch_blocks()` report the post-execution
`app_hash` for the requested block. Lookup by hash requires BDS.

Query BDS-backed history:

```python
from xian_py import Xian

address = "bob"

with Xian("http://127.0.0.1:26657") as client:
    recent_blocks = client.list_blocks(limit=5)
    token_contracts = client.get_token_contracts(limit=20)
    token_balances = client.get_token_balances(address, include_zero=False)
    currency_txs = client.list_txs_by_contract("currency", limit=20)
    transfer_events = client.list_events("currency", "Transfer", after_id=0)
    balance_history = client.get_state_history(f"currency.balances:{address}")
    print(
        len(recent_blocks),
        token_contracts.total,
        token_balances.total,
        len(currency_txs),
        len(transfer_events),
        len(balance_history),
    )
```

Use the async client in a service or worker:

```python
import asyncio
import os

from xian_py import Wallet, XianAsync


async def main() -> None:
    wallet = Wallet(private_key=os.environ["XIAN_PRIVATE_KEY"])
    async with XianAsync("http://127.0.0.1:26657", wallet=wallet) as client:
        chain_id = await client.get_chain_id()
        balance = await client.token().balance_of(wallet.public_key)
        submission = await client.token().transfer(
            os.environ["XIAN_RECIPIENT"],
            5,
            mode="checktx",
            wait_for_tx=True,
        )
        print(chain_id, balance, submission.tx_hash)


asyncio.run(main())
```

Build a resumable SQLite projection:

```python
import asyncio
import sqlite3

from xian_py import (
    EventProjector,
    EventSource,
    SQLiteProjectionState,
    XianAsync,
    merged_event_payload,
)


async def main() -> None:
    connection = sqlite3.connect("projection.db")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS transfers "
        "(event_id INTEGER PRIMARY KEY, tx_hash TEXT, amount TEXT)"
    )
    state = SQLiteProjectionState(connection)
    state.init_schema()

    source = EventSource("currency", "Transfer")

    async def apply_transfer(event, _hydrated):
        payload = merged_event_payload(event)
        connection.execute(
            "INSERT OR IGNORE INTO transfers VALUES (?, ?, ?)",
            (event.id, event.tx_hash, str(payload.get("amount"))),
        )
        state.set_int(source.key, event.id or 0)
        connection.commit()
        return True

    async with XianAsync("http://127.0.0.1:26657") as client:
        projector = EventProjector(
            client=client,
            event_sources=[source],
            get_cursor=lambda event_source: state.get_int(event_source.key),
            apply_event=apply_transfer,
        )
        await projector.sync_once()


asyncio.run(main())
```

Tune retries, transaction defaults, and watcher behavior:

```python
from xian_py import (
    RetryEvent,
    RetryPolicy,
    SubmissionConfig,
    WatcherConfig,
    Xian,
    XianClientConfig,
)


def log_retry(event: RetryEvent) -> None:
    print(
        event.operation,
        event.attempt,
        event.max_attempts,
        event.next_delay_seconds,
        event.error,
    )


config = XianClientConfig(
    retry=RetryPolicy(max_attempts=5, on_retry=log_retry),
    submission=SubmissionConfig(mode="checktx", wait_for_tx=True),
    watcher=WatcherConfig(mode="auto", batch_limit=250),
)

with Xian("http://127.0.0.1:26657", config=config) as client:
    print(client.get_chain_id())
```

The client refuses an RPC, BDS or GraphQL response body larger than
`TransportConfig.max_response_bytes` (default `MAX_RESPONSE_BYTES`, 32 MiB)
with `ResponseTooLargeError`, a `TransportError`. It stops reading at the
limit, also for chunked bodies without a length. `x402_request` reads a 402
challenge body up to `MAX_X402_CHALLENGE_BYTES` (64 KiB) and the paid resource
up to its `max_response_bytes` argument (default 32 MiB).

## Principles

- **One mental model, two clients.** Sync and async clients stay aligned, so
  the same concepts work in scripts, services, and workers.
- **Explicit transaction submission.** Choose a broadcast mode (`async`,
  `checktx`, `commit`) deliberately. The SDK does not hide retry, blocking, or
  finality behavior.
- **Plumbing, not policy.** Read models and projector loops belong in
  application code. The SDK owns the repetitive plumbing (websocket delivery,
  catch-up cursors, raw RPC decoding, typed event conversion).
- **Reference apps live alongside, not inside, the wheel.** Examples
  demonstrate how to integrate Xian into Python systems but are not part of
  the published package.
- **No node orchestration.** Operator workflow and node lifecycle live in
  `xian-cli` and `xian-stack`.

## Key Directories

- `src/xian_py/` — clients, wallet helpers, transactions, models, projectors.
  - `xian.py`, `xian_async.py` — primary sync and async clients.
  - `application_clients.py` — thin helper clients (`contract`, `token`,
    `events`, `state_key`).
  - `transaction.py`, `wallet.py`, `crypto.py` — signing, building, and
    submitting transactions.
  - `projectors.py` — reusable polling, ordering, and checkpoint primitives.
  - `models.py` — typed transaction, event, block, and status models.
  - `x402.py` — x402 exact-payment helpers for XSC-002 tokens.
- `examples/` — service, worker, and reference-app examples built on the SDK
  (`credits_ledger/`, `registry_approval/`, `workflow_backend/`,
  `x402_exact/`, `fastapi_service.py`, `event_worker.py`, `admin_job.py`).
- `tests/` — SDK transport, decoding, and integration-shape coverage.
- `docs/` — compatibility notes and SDK backlog items.

## Capabilities

- read current state via ABCI query paths and simulate readonly contract calls
- retrieve canonical contract source and Xian VM IR separately
- create, sign, and broadcast transactions with explicit `async`, `checktx`,
  and `commit` modes; wait for final receipts
- query indexed blocks, transactions, events, state history, and developer
  reward aggregates from BDS-backed nodes
- watch indexed events with websocket live delivery plus resumable BDS cursors
- watch raw live websocket events without BDS when low-latency delivery
  matters more than replayable cursors
- use thin helper clients for common patterns: contract, token, event, and
  state-key access
- sign, verify, settle and retry x402 exact payments in `currency` or another
  XSC-002 token. Use `supports_x402_token` to check the interface before
  signing. `x402_request` only signs offers matching the requested chain,
  token, settlement contract and maximum amount. It never forwards the signed
  payment to another origin: such a redirect raises `TransportError`
- build SQLite-backed read models with the shared projector primitives, using
  WebSocket wakeups and BDS cursor reconciliation

Indexed event watching uses BDS event IDs as its cursor. WebSocket messages
wake the indexed read immediately, and `WatcherConfig.poll_interval_seconds`
sets how often it checks BDS while the socket is quiet. In auto mode, indexed
reads continue from the same cursor between WebSocket reconnect attempts. Save
the last processed event ID and pass it as `after_id` to resume. Use
`watch_live_events()` or `.watch_live()` for live WebSocket delivery without a
resumable cursor.

`watch_blocks(start_height=...)` raises `RpcError` if the requested height is
older than the node's advertised retained block history. Use an archival node
to replay from that height.

The Python SDK defaults to `xian_vm_v2` for clients, signing, simulation and
receipt decoding. Use Python integers and `Decimal("0.000000000000000000000000000001")`
for contract arguments. Token helpers also accept decimal text. The SDK checks
range and precision before signing or simulation. Successful calls return typed
integers and `ContractingDecimal` values.

For archived V1 test configurations, pass `config=XianClientConfig(vm_profile="xian_vm_v1")`
to `Xian` or `XianAsync`. Standalone helpers such as `create_tx`,
`simulate_tx_async` and `get_tx_async` accept `vm_profile="xian_vm_v1"`.

## Core API Layers

- `Xian` / `XianAsync` — primary sync and async clients
- `client.contract(...)`, `client.token(...)`, `client.events(...)`,
  `client.state_key(...)` — thin helper clients for common patterns
- Typed models and error classes — predictable result handling instead of raw
  dictionaries
- `EventProjector`, `EventSource`, `SQLiteProjectionState` — reusable
  polling / ordering / checkpoint primitives for local projections
- `Wallet` — Ed25519 signing helper for Xian transactions

## Typical Use Cases

- backend APIs that read state and submit transactions
- background workers that react to indexed events
- automation jobs that reconcile or administer contracts
- local projections that mirror chain activity into an application-owned
  SQLite read model
- operator or integration scripts that need a clean Python surface over node
  RPCs and indexed queries

## Example Paths

- general SDK examples: [examples/README.md](examples/README.md)
- credits-ledger reference app: [examples/credits_ledger/README.md](examples/credits_ledger/README.md)
- registry-approval reference app: [examples/registry_approval/README.md](examples/registry_approval/README.md)
- workflow-backend reference app: [examples/workflow_backend/README.md](examples/workflow_backend/README.md)
- x402 exact-payment reference app: [examples/x402_exact/README.md](examples/x402_exact/README.md)

## Validation

```bash
uv sync --group dev --extra compile
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

## Related Docs

- [AGENTS.md](AGENTS.md) — repo-specific guidance for AI agents and contributors
- [docs/README.md](docs/README.md) — index of internal docs
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — major components and dependency direction
- [docs/BACKLOG.md](docs/BACKLOG.md) — open work and follow-ups
- [docs/RELEASING.md](docs/RELEASING.md) — fail-closed tag and package release process
- [docs/API_COMPATIBILITY.md](docs/API_COMPATIBILITY.md) — compatibility surface and stability guarantees
- [docs/SDK_REVIEW_BACKLOG.md](docs/SDK_REVIEW_BACKLOG.md) — SDK review queue
