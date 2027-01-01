# xian-py

[![CI](https://github.com/xian-technology/xian-py/actions/workflows/validate.yml/badge.svg)](https://github.com/xian-technology/xian-py/actions/workflows/validate.yml)
[![PyPI](https://img.shields.io/pypi/v/xian-tech-py.svg)](https://pypi.org/project/xian-tech-py/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/xian-technology/xian-py/blob/main/LICENSE)

`xian-py` is the Python SDK for Xian. Use it to read state, send transactions,
deploy contracts and follow events from applications, workers, automation jobs and
operator tools. It has a synchronous and an asynchronous client with the same
concepts.

Install [`xian-tech-py`](https://pypi.org/project/xian-tech-py/) from PyPI and
import `xian_py`. The [SDK guide](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md) covers every task in depth, and
the [documentation site](https://docs.xian.technology/tools/xian-py) puts it in
context. For JavaScript and TypeScript, use
[`xian-js`](https://github.com/xian-technology/xian-js).

## Overview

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

| Building block | What it does |
| --- | --- |
| `Xian`, `XianAsync` | the sync and async clients: state, simulation, transactions, blocks, history |
| `client.contract(...)`, `.token(...)`, `.events(...)`, `.state_key(...)` | small helper clients for common patterns |
| `Wallet`, `AccountWallet`, `HybridWallet` | sign with Ed25519, or with Ed25519 and ML-DSA-65 |
| `EventProjector`, `EventSource`, `SQLiteProjectionState` | build a local read model that resumes where it stopped |
| `x402_request` and related helpers | pay for HTTP resources with exact x402 payments |
| Typed models and errors | predictable results instead of raw dictionaries |

Indexed history (events, balances, transactions by sender) needs a node that runs
the BDS index. State, simulation and transactions work with every node.
Pass the complete account name to `get_token_balances`, including any
slashes. The client sends all three pagination and balance options for
such accounts so the node can distinguish them from the name.

## Quick Start

You need Python 3.14 and the RPC URL of a node. To get a local one, follow
[`xian-cli`](https://github.com/xian-technology/xian-cli#local-networks).

```bash
uv add xian-tech-py
```

Put the private key of a funded account in `XIAN_PRIVATE_KEY` and a recipient
address in `XIAN_RECIPIENT`:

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

The client estimates the chi, signs, sends and waits for the receipt.

### Optional extras

| Extra | Adds |
| --- | --- |
| `xian-tech-py[hd]` | accounts from a recovery phrase, shared with the browser and mobile wallets |
| `xian-tech-py[hybrid]` | accounts with Ed25519 and ML-DSA-65 keys, for strict networks |
| `xian-tech-py[compile]` | offline compilation from source to artifacts |
| `xian-tech-py[eth]` | Ethereum-style key helpers |
| `xian-tech-py[app]` | dependencies of the FastAPI examples |

## Common Tasks

### Check the cost of a transaction

Use `fee_policy_from_simulation(estimate["simulation"])` to read the mode,
rate and chi cap. Before simulation or with an older node, use
`client.get_fee_policy()`. For a maximum transfer, keep
`fee_reservation(chi_supplied, policy)` XIAN available for the full signed
budget. The [chi guide](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#chi-estimates)
shows how the estimate, margin and balance requirement fit together.

### Follow events

`watch` reads indexed events and can resume from the last event ID. WebSocket
messages wake it up, so new events arrive at once:

```python
import asyncio

from xian_py import XianAsync


async def main() -> None:
    async with XianAsync("http://127.0.0.1:26657") as client:
        async for event in client.token().transfers().watch(after_id=0):
            print(event.id, event.data)


asyncio.run(main())
```

Use `watch_live()` for events straight from the node, without an index and without
replay after a disconnect.
If the node repeats a matching event index or lists matches out of order,
a filtered watch raises `RpcError` before yielding that transaction's events.

To resume a transfer history pass the last integer event ID as `after_id`.
The SDK checks the entire forward page for increasing IDs before handing
any payments to a watcher or projector. Gaps between IDs are allowed.
For a filtered `event_page`, use an integer limit from 1 through 1,000.
Without a cursor the SDK preserves newest-first block order and checks
for repeated event IDs.

The transport read and total timeouts bound the wait for each subscription
acknowledgment. If it never arrives, live watches and projectors reconnect.
An indexed watch in auto mode can continue by polling. Once subscribed,
a quiet connection stays open. Use a finite, positive polling interval
and a positive integer batch limit for watches and projectors.

### Deploy and call a contract

```python
with Xian("http://127.0.0.1:26657", wallet=wallet) as client:
    client.deploy_contract("con_counter", source, mode="checktx", wait_for_tx=True)
    client.contract("con_counter").send("increment", mode="checktx", wait_for_tx=True)
```

Nodes compile the submitted source themselves, so this does not need the
`compile` extra.

### Know what happened to a transaction

- `submission.admission` is the node's first answer: `"accepted"`, `"rejected"`
  or `"unknown"`.
- `submission.finalized` means the transaction is in a committed block. It can
  have failed there.
- `submission.receipt.success` is the result of the execution.

Use one client instance per key. The guide explains
[refusals, retries and nonces](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#refusals-retries-and-nonces).

### More

The [SDK guide](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md) also covers [wallets and
recovery](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#wallets), [chi estimates](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#chi-estimates),
[indexed history](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#indexed-history), [resumable
projections](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#async-services-and-projections), [exact
numbers](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#exact-numbers-and-vm-profiles), [x402
payments](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#x402-payments), [timeouts and response
limits](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#client-configuration-and-limits) and [accounts of
strict networks](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md#accounts).

## Examples

Runnable programs live in [`examples/`](https://github.com/xian-technology/xian-py/blob/main/examples/README.md):

- `fastapi_service.py`, `event_worker.py`, `admin_job.py` — a small service, a
  worker and an automation job
- [`credits_ledger/`](https://github.com/xian-technology/xian-py/blob/main/examples/credits_ledger/README.md) — a credits ledger with a
  local read model
- [`registry_approval/`](https://github.com/xian-technology/xian-py/blob/main/examples/registry_approval/README.md) — a registry with
  an approval flow
- [`workflow_backend/`](https://github.com/xian-technology/xian-py/blob/main/examples/workflow_backend/README.md) — a backend for a
  multi-step workflow
- [`x402_exact/`](https://github.com/xian-technology/xian-py/blob/main/examples/x402_exact/README.md) — a paid HTTP API

## Principles

- **One mental model, two clients.** Sync and async clients stay aligned, so the
  same concepts work in scripts, services and workers.
- **Explicit transaction submission.** Choose a broadcast mode (`async`,
  `checktx`, `commit`) deliberately. The SDK does not hide retry, blocking or
  finality behavior.
- **Plumbing, not policy.** Read models and projector loops belong in application
  code. The SDK owns websocket delivery, catch-up cursors, RPC decoding and typed
  events.
- **Same rules as `xian-js`.** Signing, broadcast modes, chi margins and wire
  formats match the JavaScript SDK.
- **Examples stay out of the wheel.** They show how to integrate Xian and are not
  part of the published package.
- **No node orchestration.** Operator workflow and node lifecycle live in
  `xian-cli` and `xian-stack`.

## Key Directories

- `src/xian_py/` — the package
  - `xian.py`, `xian_async.py` — the sync and async clients
  - `application_clients.py` — helper clients for contracts, tokens, events and
    state keys
  - `transaction.py`, `wallet.py`, `crypto.py`, `chi.py`, `fees.py`, `nonce.py` — building,
    signing and submitting transactions
  - `account.py`, `hybrid.py`, `account_master.py`, `signers.py`, `permits.py` — hybrid accounts
    and permits
  - `projectors.py` — polling, ordering and checkpoint primitives
  - `models.py` — typed transaction, event, block and status models
  - `x402.py` — exact payments for XSC-002 tokens
- `examples/` — services, workers and reference apps built on the SDK
- `tests/` — transport, decoding, wallet and client coverage
- `docs/` — SDK guide, API compatibility, architecture, releases and backlog

## Validation

```bash
uv sync --group dev --extra hybrid --extra compile --extra hd --extra app
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

## Related Docs

- [docs/GUIDE.md](https://github.com/xian-technology/xian-py/blob/main/docs/GUIDE.md) — the task by task SDK guide
- [AGENTS.md](https://github.com/xian-technology/xian-py/blob/main/AGENTS.md) — guidance for AI agents and contributors
- [docs/README.md](https://github.com/xian-technology/xian-py/blob/main/docs/README.md) — index of internal docs
- [docs/ARCHITECTURE.md](https://github.com/xian-technology/xian-py/blob/main/docs/ARCHITECTURE.md) — components and dependency direction
- [docs/BACKLOG.md](https://github.com/xian-technology/xian-py/blob/main/docs/BACKLOG.md) — open work and follow-ups
- [docs/API_COMPATIBILITY.md](https://github.com/xian-technology/xian-py/blob/main/docs/API_COMPATIBILITY.md) — stability guarantees
- [docs/RELEASING.md](https://github.com/xian-technology/xian-py/blob/main/docs/RELEASING.md) — tag and package release process
- [docs/SDK_REVIEW_BACKLOG.md](https://github.com/xian-technology/xian-py/blob/main/docs/SDK_REVIEW_BACKLOG.md) — SDK review queue

## License

MIT, see [LICENSE](https://github.com/xian-technology/xian-py/blob/main/LICENSE).
