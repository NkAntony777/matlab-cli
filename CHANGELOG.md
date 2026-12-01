# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Release numbering follows the contract in `matlab_cli/__init__.py`:

- **MAJOR** changes are incompatible changes to the output envelope, the exit
  code table, or the error code dictionary (they also bump `schema_version`).
- **MINOR** changes add commands or options and stay backward compatible.
- **PATCH** changes fix bugs.

Every entry below is traceable to a commit in this repository's history.

## [1.6.0] - 2026-12-01

First public release of the npm package and the Apache-2.0 relicensing.

### Added

- npm distribution shell: `npm i -g matlab-cli` installs the Python source
  tree and a Node launcher that checks for a usable Python interpreter before
  dispatching to the CLI. Missing prerequisites are reported with copy-pasteable
  commands; nothing is installed automatically. A missing optional dependency is
  reported without blocking the commands that do not need it.
- Data directory resolution that works in three layouts: the source tree, an
  installed wheel, and the npm tarball. The schemas and the bundled sample
  capabilities are located by environment variable override first, then by
  package data, then by a sibling directory. When none of the three match, the
  caller must report it explicitly rather than degrade to an empty directory.
- The MATLAB driver files, the machine-readable contract, and the bundled sample
  capabilities are declared as package data, so an installed wheel carries them.
- `LICENSE` (Apache-2.0 full legal text), `NOTICE` (copyright and trademark
  statement), and this changelog.
- Original icon set (light, dark, mono, and PNG rasters) and a recorded demo of
  the CLI under `docs/assets/brand/`.
- A version consistency check that fails when the npm package version, the
  package version, and the project metadata version drift apart.

### Changed

- Relicensed from MIT to Apache-2.0, using an SPDX license expression and
  explicit license files.
- Version identifiers unified across `pyproject.toml`, `matlab_cli/__init__.py`,
  and `package.json`.
- The MCP server now types its tool parameters explicitly, keeping the string
  annotations that the MCP SDK uses to decide whether to pre-parse JSON.

## [1.5.0] - 2026-11-30

### Fixed

- The contract audit now parses the section 1.2 output-key table, which was
  previously unguarded (`ce0539e`).
- `--args` now names PowerShell 5.1 in its error hint, and `--args-file`
  tolerates a UTF-8 BOM (`ad00757`).
- The Windows PowerShell 5.1 quoting trap is documented, together with the
  workarounds (`d559fad`).
- Numeric declarations accept numeric arrays (`b5988f1`).
- Envelope hardening: deep nesting and non-finite values can no longer break
  the envelope (`8185623`).

## [1.4.0] - 2026-11-30

### Fixed

- `run --expr` returns the last expression value, so contract section 9.1 now
  holds (`821cedf`).
- The dead `MODES` copy was dropped and stale user-visible numbers corrected
  (`5f348d1`).

### Changed

- Contract sections 1.2, 4, and 9.1, the coverage counts, and the timeout
  semantics were aligned with the implementation (`58b9b9e`).
- The contract audit locks the type mapping, the mode source, the code to exit
  code mapping, and the output shapes (`0c6b49f`).

## [1.3.0] - 2026-11-30

### Added

- MCP tool parameters match the CLI one for one: `expr`, `set`,
  `capture_workspace`, and `surface` (`c5f71af`).

### Fixed

- `--backend daemon` is honoured instead of always exiting 4, and the mode
  vocabulary is frozen (`94a5707`).
- No temporary directories are left on the C drive when measuring big-data
  arguments or test argument files (`dfaa76d`).

### Changed

- `measure-latency` recycles every session it started, and the residual must
  be zero (`a8369ba`).
- Stale numbers were swept repo-wide and the documentation was realigned with
  the measurements (`2d4dae6`).

## [1.2.0] - 2026-11-30

### Added

- `provenance.transport` is decoupled from the backend name. The values are
  `daemon-socket`, `engine-attach`, `batch`, `runmat`, and `fake`, and
  they are generated from a single source in `core.py` and locked by a
  contract test (`7c9a225`).

### Fixed

- A shallow capability-directory fingerprint for the current working directory:
  the fast path went from 3.6 s to 0.2 s in a large workspace (`02c1727`).
- `session stop` resolves an alias and errors on an unknown name instead of
  silently doing nothing (`c465b7e`).

### Changed

- `measure-latency` uses a fresh session per big-array size and recycles its
  own sessions (`ba2c5d3`).
- Documentation was realigned with the measured numbers, covering the
  RunMat backend, the big-data path, and the cold path (`5e7904a`).

## [1.1.0] - 2026-11-30

### Added

- The daemon transport, so the resident session doubles as the request server.
  The fast path dropped from about 603 ms to about 220 ms (`aa094b1`).
- The performance regression guard: `python tools/measure-latency.py --check`
  exits non-zero when a threshold is exceeded (`aa094b1`).
- The big-data file channel, package and classmethod discovery, and the RunMat
  backend (`aa094b1`, `a7c1bef`).
- RunMat mode and transport labels plus backend information (`f67a695`).

### Fixed

- A session readiness signal and orphan self-healing, which removed the
  "Unknown exception" failure (`f41e725`).
- Dead-session self-healing retries a stale endpoint or an orphan instead of
  treating it as fatal (`53bece3`).

## [1.0.0] - 2026-11-30

### Added

- The frozen contract: a shared output envelope, the exit code table, the error
  code dictionary, and the JSON-to-MATLAB type mapping (`9c93d61`).
- Capability discovery, the session lifecycle, and the MCP stdio exit
  (`9c93d61`).
- A packaging and installation path (`9c93d61`).
- A no-warmup fast path, the generic execution entry point, workspace
  read and write, the complete type bridge, and the capability coverage matrix
  (`d4d1d64`).
- An initial prototype covering the contract, sessions, and a two-backend
  baseline (`c10e79d`).
