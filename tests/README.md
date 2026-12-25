# Tests

## Purpose

Tests of the Python SDK: transport, decoding, signing and the high-level helpers.

## Contents

- `unit/` — one file per SDK area, with fake HTTP responses
- `test_hybrid_wallet_approval.py` — approval of hybrid account transactions
- `fixtures/` — test vectors

## Notes

- Encoding tests also read the shared transaction fixtures of
  [`xian-contracting`](https://github.com/xian-technology/xian-contracting/tree/main/tests/fixtures).

## Next

- Run `uv run pytest` from the repo root.
