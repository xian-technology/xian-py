# API Compatibility

The `src/` migration in this repo preserved the public import surface:

- `from xian_py import Xian, XianAsync, Wallet, XianException`
- `from xian_py import run_sync, to_contract_time`

Internal module cleanup can continue later, but package consumers should not
need import-path changes because of the layout migration.

## Next Breaking SDK Release

The VM-only runtime cleanup is a breaking SDK release. The old
`get_contract(...)` alias has been removed from both `Xian` and `XianAsync`.
Contract submission is source-only: callers pass cleartext source to
`submit_contract(name, code, ...)` or `deploy_contract(name, source, ...)`.
Nodes compile submitted source and persist canonical IR.
Consumers must use the explicit retrieval APIs:

- `get_contract_source(contract)` for canonical contract source
- `get_contract_ir(contract)` for Xian VM IR

Low-level transaction helpers are async-only. Use `Xian` for synchronous
client calls, or call the explicit `*_async` functions from async code.
Ethereum wallet helpers expose `address`; they no longer alias that value as
`public_key`.

`HDWallet.get_wallet(account_index=0)` now uses the same indexed Xian mnemonic
derivation as `Wallet.from_mnemonic`, the browser wallet, and the mobile wallet.
The former SLIP-0010 derivation-path API is removed. Callers must pass an
integer account index, not a path list. This pre-launch change intentionally
changes accounts previously derived through the path API. It does not change
Ethereum derivation or existing private-key imports.

Automatic chi adds a call-specific margin to the simulated `chi_used`,
normally `CHI_ESTIMATE_MARGIN` (2 chi). The simulation’s `max_tx_chi`
caps this supply. `chi_to_supply(estimated, contract, function, max_tx_chi=cap)`
uses the same rule. Omitting the keyword or using an older simulation keeps
the previous `MAX_TX_CHI` default (200,000). The old configurable chi headroom
rule is removed: `suggest_chi_supplied`, `DEFAULT_CHI_MARGIN`,
`DEFAULT_MIN_CHI_HEADROOM`, `SubmissionConfig.chi_margin` and
`SubmissionConfig.min_chi_headroom`, the `XianAsync.DEFAULT_CHI_MARGIN` and
`XianAsync.DEFAULT_MIN_CHI_HEADROOM` attributes, the `chi_margin` and
`min_chi_headroom` arguments of every send helper and of `estimate_chi`, the
`settlement_chi_margin`/`settlement_min_chi_headroom` options of
`XianX402Facilitator`, and the `suggested` key of `estimate_chi`. Callers
supply `chi_to_supply(estimated)` (or let the send helpers estimate). On contract clients a
leftover `chi_margin=` keyword is now passed to the contract as a call
argument, so remove it.

The generic shielded relayer service, its Python clients and models, and the
Groth16 shielded output and receipt queries have been retired. Native XIAN
private payments use the wallet’s MatRiCT+ prover and ordinary signed RPC
submission.

## Transaction Submission

Read `TransactionSubmission.admission` for the observed CheckTx outcome.
Values are `"accepted"`, `"rejected"`, and `"unknown"`. Use `finalized` and
`receipt.success` to verify committed execution. The former `accepted`
boolean has been removed.

## Additive Surface

- `Wallet.from_mnemonic(mnemonic, account_index=0)` derives accounts with the
  canonical Xian mnemonic scheme shared with the browser and mobile wallets.
  It is additive and does not change existing `Wallet` constructor behavior.

Release checklist:

- tag as the next breaking pre-1.0 version, for example `0.5.0`
- call out the removed `get_contract(...)` alias and source-only deployment
  submission path in release notes
- call out removed low-level transaction sync wrappers and the removed
  `EthereumWallet.public_key` address alias
- call out the removed chi headroom API and call-specific estimate margins
  (`chi_to_supply`, `CHI_ESTIMATE_MARGIN`, `MAX_TX_CHI`)
- done: downstream examples use `deploy_contract(...)` / source submission
- keep `/contract_source/<name>` and `/contract_ir/<name>` as the explicit SDK
  retrieval paths for deployed source and canonical IR
