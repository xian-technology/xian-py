# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-py/releases).

## Unreleased

### Fixed

- Reading the balance of a token that does not exist says so. It reported an
  "Unsupported balance type" before.

## 0.8.3 - 2026-12-25

### Fixed

- `xian-tech-py[compile]` installs together with `xian-tech-contracting` 1.5.0.
  It now uses `xian-tech-compiler-core` 0.4.0, which refuses some contracts that
  it accepted before. See the changelog of that package.
