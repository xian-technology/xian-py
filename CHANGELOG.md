# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-py/releases).

## Unreleased

### Changed

- `send` only pays an address of 64 lowercase hex characters or a deployed
  contract, and raises `ValueError` for anything else. A token sent to a
  mistyped address was lost. `send_tx` still takes any text.
- `propose` and `vote` of a DAO and `unlock` of `con_dao_power` get 250 chi more
  than their simulation (`DAO_CHI_MARGIN`). A vote that turned the result could
  run out of chi.

### Fixed

- Reading the balance of a token that does not exist says so. It reported an
  "Unsupported balance type" before.

## 0.8.3 - 2026-12-25

### Fixed

- `xian-tech-py[compile]` installs together with `xian-tech-contracting` 1.5.0.
  It now uses `xian-tech-compiler-core` 0.4.0, which refuses some contracts that
  it accepted before. See the changelog of that package.
