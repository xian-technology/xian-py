# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-py/releases).

## Unreleased

### Breaking

- Send strict native deposits and withdrawals through binary broadcast with the admission revision 8 account codec.

## 0.10.0 - 2027-01-01

### Added

- Read execution fees from simulations or use `get_fee_policy()` before
  a call. `execution_fee` and `fee_reservation` return exact XIAN amounts.
- Automatic chi margins respect the simulated chain cap. Pass
  `max_tx_chi` to `chi_to_supply` to apply the same cap when preparing a
  transaction manually.

### Fixed

- Filtered event pages reject non-integer limits before the node can
  substitute a default page size. Newest-first scans also reject repeated
  event IDs and impossible cursors.
- A filtered live watch rejects repeated or out-of-order match indexes
  before delivering any events from that transaction.
- Watches and projectors validate polling intervals and batch limits before
  reading. An infinite wait could stall a quiet feed indefinitely.
- Resumed event reads reject non-integer cursors and stale or out-of-order
  rows before a projector can apply a payment twice.
- Event watchers and projectors recover when a node opens a WebSocket
  but never acknowledges the subscription. Previously this could stop
  all delivery on a watch or disable live wakeups on a projector.
- Token balance queries keep slashes and segments like `/include_zero=true`
  in an account name separate from the query options.
- The SDK rejects invalid receipt wait times before sending transactions
  or creating account upgrade files. An upgrade also limits its polling
  sleep to the time remaining before the deadline.
- GraphQL event reads reject missing and repeated rows, invalid event IDs
  and inconsistent page order. Previously a malformed page could silently
  drop a payment or count it twice.
- `event_page` rejects repeated and out-of-range events when reading forward
  from a cursor, so a stale page cannot replay earlier payments.
- `list_events` and `get_events_for_tx` preserve transaction and event indexes
  when reading history through GraphQL. Both indexes used to be missing.
- When a projector follows several events, it applies them in ID order across
  pages. A later event could reach a read model before an earlier event from
  another source, even when both were already indexed.
- `get_events_for_tx` follows every GraphQL page. Transactions with more
  than 1,000 events could appear incomplete. The pages share one response
  size limit, and oversized reads fail without a retry.

## 0.9.0 - 2026-12-28

### Breaking

- A new account needs no registration on a strict network, so the operation `create` and
  `MasterAccountTransitionDraft.create` are gone. Use `AccountWallet`. Backups of accounts
  that were never registered work at once.
- `create_account_master` makes masters of version 3, whose address is the same on every strict
  network. With a bare `seed` and no address it needs the `version` that made the account.
  Backup files of versions 1 and 2 open the same accounts as before.

### Added

- `AccountWallet` in `xian_py.account`: an account from a recovery phrase, offline and free.
  Its address is known at once, it can receive, and it simply sends. The first transaction
  carries the public keys; the client finds out by itself when that is due.
- `account_to_show` tells which address of a phrase is of use on a network.
- `AccountError` says in plain words why an account can't sign: its keys were replaced, the
  network has no such accounts, or a permit needs a first transaction. An x402 facilitator
  tells a payer the same.
- `xian_py.upgrade` moves an old Ed25519 address to new keys on a strict network
  that lists it. It reads an old private key or the recovery phrase of any earlier
  wallet, saves and reopens the encrypted new keys before it signs, and continues
  in the same folder if it was stopped.
- The client accepts a strict account policy with `enrollment_open`. It refused
  such a network before, also for accounts that already had new keys.

### Fixed

- Every automatic nonce is at least the one the node names. A send was refused once with
  "nonce was already used" after another program with the same account had sent something.
- `xian-tech-py[compile]` installs together with `xian-tech-contracting` 1.5.0.
  It now uses `xian-tech-compiler-core` 0.4.0, which refuses some contracts that
  it accepted before. See the changelog of that package.
- `send` only pays an address of 64 lowercase hex characters or a deployed
  contract, and raises `ValueError` for anything else. A token sent to a
  mistyped address was lost. `send_tx` still takes any text.
- `propose` and `vote` of a DAO and `unlock` of `con_dao_power` get 250 chi more
  than their simulation (`DAO_CHI_MARGIN`). A vote that turned the result could
  run out of chi.
- `vote` of `validators` and `governance` gets 1,900 chi more than its simulation
  (`VALIDATOR_VOTE_CHI_MARGIN`). When several validators voted at once, the vote
  that decided ran out of chi and the proposal stayed open. A vote that does not
  decide pays 950 chi for it. With more than 13 validators or `hybrid` selection
  a deciding vote can still run out of chi: vote again.
- Sending the same transaction again after it ran (same nonce and arguments)
  returns its receipt. It was reported as rejected, although the payment had
  gone through.
- Live events (`watch_live_events`) survive a transaction whose message is larger
  than 4 MiB. The connection dropped before, and the event and those until the
  reconnect were lost.
- `get_balance` of a token that does not exist raises `TokenNotFoundError`. It
  reported an "Unsupported balance type" before.
- `get_balance` returns 0 for an account without an entry in a token that has no
  `balance_of`, or whose `balance_of` returns `None`. When the node is busy or
  unreachable, the error says that and no longer asks whether the token exists.
- `cancel_payout` of `dao` gets 40 chi more than its simulation
  (`CANCEL_PAYOUT_CHI_MARGIN`). When two validators cancelled a treasury payout at
  the same moment, the second call ran out of chi and the payout kept waiting.
