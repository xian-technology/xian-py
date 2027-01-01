# SDK Guide

Task by task guide to `xian-py`. Start with the [README](../README.md) for the
installation and a first transaction.

The examples assume a running node at `http://127.0.0.1:26657`. Use
[`xian-stack`](https://github.com/xian-technology/xian-stack) or
[`xian-cli`](https://github.com/xian-technology/xian-cli) to start a local node,
then pass the same RPC URL into the SDK.

- [Wallets](#wallets)
- [Node and indexer health](#node-and-indexer-health)
- [Reading state](#reading-state)
- [Sending transactions](#sending-transactions)
- [Deploying contracts](#deploying-contracts)
- [Indexed history](#indexed-history)
- [Watching events](#watching-events)
- [Async services and projections](#async-services-and-projections)
- [Exact numbers and VM profiles](#exact-numbers-and-vm-profiles)
- [x402 payments](#x402-payments)
- [Client configuration and limits](#client-configuration-and-limits)
- [Accounts](#accounts)

## Wallets

Create or import a wallet. This one is for networks that still accept Ed25519 alone; for a strict
network see [Accounts](#accounts):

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

## Node and indexer health

Inspect node and indexer health:

```python
from xian_py import Xian

with Xian("http://127.0.0.1:26657") as client:
    status = client.get_node_status()
    bds = client.get_bds_status()
    print(status.network, status.latest_block_height, status.catching_up)
    print(bds.indexed_height, bds.height_lag, bds.alerts)
```

Use `get_node_status()` to inspect the Malachite version, signing telemetry,
and active validator information. Check `get_bds_status().index_ready` separately
from the node's sync state and the indexer's height lag.

`get_block(height)` falls back to retained committed history when BDS is
disabled. Both this path and `watch_blocks()` report the post-execution
`app_hash` for the requested block. Lookup by hash requires BDS.

## Reading state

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

## Sending transactions

Estimate chi, submit a transaction, and wait for finality:

```python
import os

from xian_py import Wallet, Xian, chi_to_supply, fee_policy_from_simulation, fee_reservation

wallet = Wallet(private_key=os.environ["XIAN_PRIVATE_KEY"])

with Xian("http://127.0.0.1:26657", wallet=wallet) as client:
    estimate = client.estimate_chi(
        "currency",
        "transfer",
        {"to": os.environ["XIAN_RECIPIENT"], "amount": 5},
    )
    simulation = estimate["simulation"]
    if simulation["status"] != 0:
        raise RuntimeError(simulation["result"])
    policy = fee_policy_from_simulation(simulation) or client.get_fee_policy()
    budget = chi_to_supply(
        estimate["estimated"], "currency", "transfer", max_tx_chi=policy["max_tx_chi"]
    )
    print("XIAN required for fees", fee_reservation(budget, policy))
    submission = client.token().transfer(
        os.environ["XIAN_RECIPIENT"],
        5,
        chi=budget,
        mode="checktx",
        wait_for_tx=True,
    )
    print(submission.tx_hash, submission.admission, submission.finalized)
    if submission.receipt:
        print(submission.receipt.success, submission.receipt.chi_used)
```

### Results

`admission` reports the observed CheckTx response as `"accepted"`,
`"rejected"`, or `"unknown"`. Async acknowledgments, duplicate notices,
and RPC refusals leave admission unknown. A refusal before CheckTx sets
`submitted=False`. A CheckTx rejection sets `admission="rejected"`.

`finalized` indicates inclusion in a committed block, including failed execution.
Read `receipt.success` for the execution outcome. The client gets the receipt
from the `commit` response or by polling with `wait_for_tx=True`.

### Chi estimates

`estimate_chi` returns the simulated `estimated` chi with the full
`simulation`. Completed simulations include `tx_fee_mode`, the chain cap
`max_tx_chi`, `chi_rate` as a string in chi per XIAN and `estimated_fee`
as a decimal string in XIAN. `fee_policy_from_simulation` checks the quote
and returns a policy with an integer rate. It returns `None` if all fee
fields are absent. In that case, or before simulation, `get_fee_policy()`
reads both committed records at the same height. A malformed policy or a
failed read must stop fee calculation.

Only `free_metered` means the execution fee is waived. On `paid_metered`
chains, `execution_fee(chi, policy)` truncates to 30 fractional digits,
just like `estimated_fee`. Even a paid estimate can round to zero. To set
a maximum transfer, subtract `fee_reservation(budget, policy)` from the
available XIAN using exact arithmetic. This rounds the whole supplied chi
budget up to 30 fractional digits to cover admission. Both helpers return
`Decimal`. Separate private payment requirements still apply.

`chi_to_supply(estimated, contract, function, max_tx_chi=cap)` adds a margin
of `CHI_ESTIMATE_MARGIN` (2 chi) for ordinary calls. It clips the margin to
the cap and raises `TransactionError` when the estimate already exceeds it.
Automatic sends use the cap in the simulation. The default without a cap
is `MAX_TX_CHI` (200,000). An explicit `chi` always wins unchanged. The margin covers a transaction that lands between
the estimate and execution and grows a stored value by a byte, which costs one
chi more; a paid transaction pays half of the chi it leaves unused, so the
margin costs at most one chi. Withdrawals from a validator (`undelegate`,
`unbond_self`) get `WITHDRAWAL_CHI_MARGIN` (20 chi) and `claim_unbond` gets
`CLAIM_UNBOND_CHI_MARGIN` (120 chi), because other withdrawals can change the
queue. A `vote` of `validators` or `governance` gets `VALIDATOR_VOTE_CHI_MARGIN`
(1,900 chi), because it can be the one that decides, and `cancel_payout` of `dao`
gets `CANCEL_PAYOUT_CHI_MARGIN` (40 chi) for the same reason; pass the call, as in `chi_to_supply(estimated, contract, function)`. A
generous explicit `chi` pays half of its unused budget. A node without room for
a simulation is asked up to three more times.
If the state changes more than that (for example a pool moved or a recipient
was created), the transaction can still run out of chi and fails with
`Out of chi.`; estimate again and resubmit. Automatic sends simulate with
the nonce they sign with (`estimate_chi(..., nonce=n)`; its digits are bytes
the transaction pays for) and raise `SimulationError`, carrying the
simulation's error text, instead of submitting a call whose simulation
failed, which would fail on chain and pay its fee. xian-js uses the same rule.

### Refusals, retries and nonces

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

The node refuses a transaction that already ran, because its own nonce is used.
The client then looks up the hash and returns the receipt, with
`admission="unknown"`. To repeat an uncertain call, pass the nonce from
`details["nonce"]`: only one transaction runs with it. Pass the same arguments and
the same `chi` too, otherwise the bytes differ and you see the refusal.

Send with one client instance per key. Two clients or processes that send at the
same moment can read the same nonce, and only one transaction runs with it. The
other call gets `submitted=False` and "a transaction with this sender and nonce
is already pending": send it again. Only an Ed25519 key that makes the same call
twice signs the very same transaction. Then both calls report that one receipt, so
compare the transaction hashes when two equal payments must both happen.

If a broadcast response contains a hash that differs from the signed bytes,
the SDK raises `RpcError`. Look up the local hash in `details["tx_hash"]`
before sending again. A mismatched response leaves execution uncertain.

When broadcasting signed bytes through the low-level RPC helpers, use
`xian_py.transaction.classify_broadcast_response` to interpret a node's reply.
For example, after a sync broadcast the classifier identifies CheckTx evidence,
node refusals and duplicate submissions without a receipt lookup.

## Deploying contracts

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

## Indexed history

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

## Watching events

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

### Live events without an index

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

## Async services and projections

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

When the node cannot serve transaction events directly, `get_events_for_tx`
reads the full history of that transaction through GraphQL. All pages together
must fit in `TransportConfig.max_response_bytes`. Both this method and
`list_events` report the event's position in the chain as `block_height`,
`tx_index` and `event_index` on either read path.

An `EventProjector` reads up to `batch_limit` events per source, capped at
1,000. It applies the events in increasing ID order across sources. A full
page can delay later events from other sources until the next call. Keep
calling `sync_once()` until it returns zero to catch up, or use
`run_forever()`. Use the same index for every source and save each cursor
in the same transaction as the change it describes.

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

## Exact numbers and VM profiles

The Python SDK defaults to `xian_vm_v2` for clients, signing, simulation and
receipt decoding. Use Python integers and `Decimal("0.000000000000000000000000000001")`
for contract arguments. Token helpers also accept decimal text. The SDK checks
range and precision before signing or simulation. Successful calls return typed
integers and `ContractingDecimal` values.

For archived V1 test configurations, pass `config=XianClientConfig(vm_profile="xian_vm_v1")`
to `Xian` or `XianAsync`. Standalone helpers such as `create_tx`,
`simulate_tx_async` and `get_tx_async` accept `vm_profile="xian_vm_v1"`.

## x402 payments

The SDK signs, verifies, settles and retries x402 exact payments in `currency` or
another XSC-002 token. Use `supports_x402_token` to check the interface before
signing. `x402_request` only signs offers matching the requested chain, token,
settlement contract and maximum amount. It never forwards the signed payment to
another origin: such a redirect raises `TransportError`. The
[exact payment example](../examples/x402_exact/README.md) shows a complete
service.

## Client configuration and limits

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

Set a finite, positive `timeout_seconds` and a finite, non-negative
`poll_interval_seconds` when waiting for a receipt. A zero interval polls
again immediately. Account upgrades use the same rules for `timeout_seconds`
and `poll_seconds`. Invalid settings are rejected before signing or sending.

The client refuses an RPC, BDS or GraphQL response body larger than
`TransportConfig.max_response_bytes` (default `MAX_RESPONSE_BYTES`, 32 MiB)
with `ResponseTooLargeError`, a `TransportError`. It stops reading at the
limit, also for chunked bodies without a length. `x402_request` reads a 402
challenge body up to `MAX_X402_CHALLENGE_BYTES` (64 KiB) and the paid resource
up to its `max_response_bytes` argument (default 32 MiB).

For visibility into transport retries, attach a callback to
`RetryPolicy(on_retry=...)`. The callback receives a typed `RetryEvent` with
the operation kind, attempt number, next backoff delay, and exception.

## Accounts

On a strict network (version 2 of `_accounts.policy`) an account needs no registration. Its
keys exist as soon as its recovery phrase does, and with them its address: 64 lowercase
hex characters, the same on every strict network and in every Xian wallet. Install the
extras `hybrid` and `hd`:

```python
from xian_py import Xian
from xian_py.account import AccountWallet

account = AccountWallet.from_mnemonic(phrase)  # account_index=1 for the next one
print(account.public_key)  # offline and free; the account can receive now

with Xian("http://127.0.0.1:26657", wallet=account) as client:
    client.send(5, to_address)
```

Ed25519 and ML-DSA-65 sign together. The first transaction carries the public keys, which
cost no extra chi, and the network keeps them. The client finds out by itself which form
is due: it asks for the committed keys before a signature until it has seen them. Several
transactions sent before the first is in a block work too.

- `AccountWallet.generate()` makes an account without a phrase. Keep `master_seed`.
- `account.on_chain(chain_id)` is the `HybridWallet` for one network. It signs permits
  and approvals.
- `account.sign_transaction(payload)` signs offline. It carries the keys, which a strict
  network also accepts later, as long as they were never replaced.
- `account_to_show(client, old_address, new_address)` tells which address of a phrase is of
  use on a network.
- An `AccountError` says in plain words why an account can't sign. Its `code` is `keys_replaced`
  (the phrase alone no longer opens the account), `not_here` (the network has no such
  accounts) or `first_transaction_needed` (a contract can check a permit or an x402
  payment only after the network has the keys).

`account.master(chain_id)` is the backup of these keys for one network, and
`export_account_master(master, password)` from `xian_py.account_master` encrypts it with a
password of at least 12 characters. It is also the authority to replace the keys. After
that the new backup file opens the account, and the phrase does not.

`create_account_master(chain_id, seed=seed, version=version)` recomputes an account from a bare
seed. State the version that made it: 2 up to `xian-tech-py` 0.8.2, 3 since. Backup files of
versions 1 and 2 stay valid and open the same accounts. A saved active backup
of a self-made account that was never registered works at once.

A service can load only an encrypted active-role backup with
`xian_py.signers.load_signing_wallet`, binding its chain and expected address, and pass the
wallet to the normal sync or async client.

For a migration-enabled version-1 registry, construct
`MasterAccountTransitionDraft(chain_id, existing_sender, 0)` and sign `enroll`
with the existing seed. A version-2 registry
requires hybrid authorization for every spend. To rotate or recover an account that has sent
its first transaction, construct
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
as in the [exact payment example](../examples/x402_exact/README.md).

### Move an old address to new keys

A strict network can list addresses of an earlier network. Each of them can register
new keys once with its old Ed25519 key, as long as `enrollment_open` in
`_accounts.policy` is true. Install the extras `hd` and `hybrid`:

```python
from getpass import getpass
from pathlib import Path

from xian_py import XianAsync
from xian_py.upgrade import find_listed, old_wallets, upgrade_account

async with XianAsync("http://127.0.0.1:26657") as client:
    wallet = await find_listed(client, old_wallets(getpass("Old key or phrase: ")))
    result = await upgrade_account(
        client, wallet, Path("my-new-keys"), getpass("New password: "), chain_id=CHAIN_ID
    )
```

`old_wallets` accepts a private key or a recovery phrase, and tries each way in which
released wallets made keys from a phrase. The folder gets `master.json` with the new keys,
encrypted, before anything is signed. Copy it to a second place: whoever loses it and the
password loses the account. `confirm` can show the plan and wait for the holder.

If the status is `pending`, or the program stopped at any point, run it again with the
same folder. It keeps the saved keys, and the network accepts only one upgrade.
Afterwards spend with `active.json` through `load_signing_wallet`. An
`UpgradeError` has a `code` such as `not_listed`, `closed` or `balance_too_low`.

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
payload. A first transaction has the tag `XIAN\x02` and the 3,968 bytes of the four public
keys after the frame. Migration-network spends and all account transitions use the
ASCII-hex envelope. `prepare_transaction(signed).submitted_bytes` and
`.tx_hash` report the exact submitted bytes and hash. Both envelope formats
use the node's JSON-RPC endpoint. Persist `.json_bytes`
for exact replay. For offline use with an older unmarked active-role backup,
supply the trusted `policy_version=1` or `2` to the signer or loader. The
online client queries the committed policy for unmarked credentials. Admission
refusals do not cause retries in another format.
