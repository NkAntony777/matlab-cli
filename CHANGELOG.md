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

## [1.8.1] - 2026-12-05

Patch release for a Linux process-lifecycle defect that was fixed in the source
tree after the 1.8.0 npm tarball had been built.

### Fixed

- **POSIX process state and image detection.** The 1.8.0 npm tarball contained
  `matlab_cli/procstat.py` from before commit `bee6f22`. On Linux it lacked the
  `/proc/<pid>/stat` zombie-state check and the `/proc/<pid>/comm` process-image
  lookup. A zombie therefore still looked alive to `os.kill(pid, 0)`: asynchronous
  jobs could remain `running` instead of being reconciled, `job cancel` could
  report `JOB_CANCEL_FAILED` after a pointless wait, orphan MATLAB sessions were
  not reaped (holding a single-user licence), and stale registry entries could
  permanently exhaust `SESSION_LIMIT_EXCEEDED`. In minimal containers without
  `procps`, the missing `/proc/<pid>/comm` fallback also made
  `kill_pid(expect_image=...)` conservatively refuse to kill. 1.8.1 ships the
  corrected `procstat.py` from `bee6f22`.

### Verification (2026-12-05, Windows 10, Python 3.12.15)

- Default profile: 978 passed, 60 skipped, 0 failed (1038 tests; 103 subtests).
  The 60 skips are the same real-MATLAB / performance-guard gated tests as before.
- `python tools/gen-schemas.py --check`: OK for all three schemas.
- `git diff --check`: clean.

## [1.8.0] - 2026-12-04

Feature expansion plus a reliability and safety hardening pass. Every change is
locked by a test in `test/`; the default test profile is hermetic (fake backend,
private `MATLAB_CLI_HOME`, no MATLAB). The error code dictionary grows from 29 to
35 codes; all six additions are new codes and `schema_version` is unchanged. The
published performance baseline (`tools/perf-baseline.json`) is **not** re-measured
in this release: the start-up figures quoted below are the inline measurements
recorded on the development machine while each change was written.

### Added

- **`job` — asynchronous long-running jobs.** `job submit <fn> --args '<json>'`
  (the same parameter surface as `run`) returns a job id immediately; a detached
  worker process runs the same `run` implementation, so `job result <id>` replays
  that call's original envelope and exit code. Follow-ups:
  `job status | result [--wait <s>] | cancel | list | purge`. State machine
  `starting → running → succeeded | failed | cancelled | lost`, reconciled against
  worker pid liveness on every read (a job never stays `running` forever). Job ids
  pass a strict syntax check before anything touches the file system; `cancel`
  verifies the process image before killing; active jobs are capped
  (`max_active_jobs`, default 8) and the store is pruned above 200 finished jobs.
  New codes: `JOB_NOT_FOUND` (3), `JOB_LIMIT_EXCEEDED` (4),
  `JOB_RESULT_UNAVAILABLE` (4), `JOB_CANCEL_FAILED` (4).
- **`describe <id>`** — one capability's full entry plus a copy-paste call
  template; an unknown id is `USAGE_UNKNOWN_CAPABILITY` (2) with candidates.
- **`run --expr-file <path>`** — long MATLAB code read from a file (mutually
  exclusive with `--expr`; part of the batch conflict set).
- **`list --filter / --limit / --offset`** — case-insensitive id/relpath filter
  and paging; `output.total` is the filtered, pre-paging count.
- **`--out-file <path>` / `--out-format envelope|output|value`** on every
  command — atomic write (temp file + `os.replace`), stdout unchanged. A failed
  write is `OUTPUT_WRITE_FAILED` (4) and the result stays in `output`; when the
  call already failed, the primary error is kept and the write failure is recorded
  in `warnings`.
- **Multiple return values.** `run` derives MATLAB's `nargout` from the declared
  outputs: zero-output functions no longer fail with `MATLAB:TooManyOutputs`, and
  for N > 1 every value is returned in `output.values` (`output.nargout` echoes
  the count). A value that cannot be encoded fails the whole call with
  `error.detail.output_index`; `varargout` takes one value and warns
  `VARARGOUT_NARGOUT_ASSUMED` instead of pretending the count is known.
- **`doctor --strict`** turns FAIL checks into `BACKEND_UNAVAILABLE` (4);
  `output.healthy` and `output.failed_checks` are always reported.
- **Artifact root confinement** (`ARTIFACT_OUTSIDE_ROOT`, exit 1) with the
  explicit opt-out `--artifact-allow-outside`.
- **MCP**: the `matlab_describe` and `matlab_job` tools (nine tools in total)
  and the new options on the existing tools; CONTRACT §7's parameter table stays
  enforced by `test/test_mcp_params.py`.
- **GitHub Actions workflow** (`.github/workflows/ci.yml`): Ubuntu and Windows ×
  Python 3.10 and 3.12, running `tools/gen-schemas.py --check` and the full
  default test profile.

### Fixed

- **Artifact confinement.** `collect_artifacts` did not validate paths: a
  capability could name any absolute path or `../../..` and the CLI would read
  and hash it, leaking the existence, size and sha256 of host files. Paths are
  now compared by `realpath` against the allowed roots (`--artifact-dir`, the
  working directory, the capability directory, the system temp directory; a link
  pointing outside counts as outside). The RunMat driver also doubles single
  quotes in script paths before building `run('...')` (a quote in a file name
  could inject MATLAB code).
- **Replay safety.** The degradation and self-heal chain in `core._execute` only
  looked at the error code, so a daemon disconnect *after* the request was sent —
  or an engine call that died mid-flight — was silently re-run on another
  backend, doubling side effects. Automatic replay now requires
  `CliError.retry_safe`, which is set only where the request provably never
  reached MATLAB (missing endpoint, connection refused, engine import or
  handshake failure, missing executable, failed workspace pre-clear). Every other
  failure reports `error.detail.outcome = "uncertain"` and `replayed = false`.
- **Engine `ensure_path`** wrote its "done" stamp before doing the work and
  swallowed `addpath`/`rehash` errors, so one failure was final and silent. It
  now raises `BACKEND_UNAVAILABLE` (retry-safe) and retries on the next call.
- **Sessions and processes.**
  - A corrupt `sessions.json` was silently treated as `[]` and then overwritten,
    orphaning live sessions. It is now quarantined as
    `sessions.json.corrupt-<timestamp>`, reported as `INTERNAL_ERROR`, and keeps
    being reported until a human resolves the sentinel file.
  - `kill_pid` returned `True` unconditionally and never checked who owned the
    pid. It now verifies the process image before killing (a recycled pid is left
    alone) and reports `taskkill` / `os.kill` failures.
  - `heal()` no longer kills a healthy holder when `matlab_pid` is unknown
    (unknown is not dead: `procstat.pid_state` is tri-state).
  - A self-started engine only kills the pid MATLAB itself reported
    (`feature('getpid')`), not the pre/post `matlab_pids()` difference, which
    could include somebody else's freshly started MATLAB.
  - `session start --detached` takes the same startup lock as auto-start and
    re-checks the session limit inside it.
  - Breaking or removing a stale queue lock is atomic under a guard mutex (read
    pid → liveness → remove could delete a lock another process had just
    re-created); `release()` only deletes its own lock file.
  - Every cross-process mutex has a 30 s deadline; the POSIX branch used to block
    forever.
  - `session stop` reports `surviving_pids` and keeps the registry entry when a
    process could not be killed (it used to unregister anyway, hiding a MATLAB
    that still held the licence).
  - `rebuild_our_session(force=True)` no longer terminates a session that is
    merely still initialising, nor hands back the dead endpoint it was asked to
    replace.
  - `holder.log` tails are redacted before they reach `error.detail` (other
    sessions' pids no longer leak).
  - `matlab -batch` and RunMat timeouts kill the whole process tree
    (`matlab.exe` is a launcher; the real MATLAB is its child). The engine
    backend keeps its temp directory after a soft timeout because MATLAB may
    still be writing into it, and reclaims it at process exit (or on the next
    call after a one-hour grace period).
- **Workspace.** Batch items sent over the daemon never cleared the base
  workspace and still reported `workspace_cleared: null`: the server-side engine
  backend is persistent regardless of `attached`. A failed clear is a
  `RUNTIME_ERROR` (`phase = workspace_clear`) instead of `workspace_cleared:
  true`.
- **Input validation.**
  - JSON `null` in arguments is `INPUT_TYPE_UNSUPPORTED` (3) everywhere, as the
    type-mapping table already said — including nested and mixed containers.
  - Integers beyond ±2^53 were missed in mixed containers
    (`{"a": [1, [2], 9007199254740993]}` went straight to MATLAB).
  - `--args-file`, `--batch-file` and `--expr-file` are size-checked before they
    are read and read at most `limit + 1` bytes; a non-UTF-8 file is
    `INPUT_INVALID_JSON`, not `INTERNAL_ERROR`.
  - `--set` names follow MATLAB identifier rules (letter-first, no reserved
    words, `namelengthmax`); a repeated name is `USAGE_BAD_ARGUMENT` instead of
    silently overwriting.
  - `--batch '[]'` is `INPUT_EMPTY` instead of a successful-looking empty run.
  - Extra arguments of a `varargin` function keep document order (they were
    sorted alphabetically); `"varargin": [...]` is expanded into positional
    arguments instead of being dropped; mixing both forms is
    `USAGE_CONFLICTING_ARGUMENTS`.
  - The same capability directory given twice with a different case or through a
    link is listed once (it used to be listed twice and reported as
    `DUPLICATE_CAPABILITY_ID`).
- **Daemon transport.** `--queue-timeout 0` is no longer turned into 30 s; the
  connect phase never uses a non-positive timeout (which raised
  `BlockingIOError`, misread as "endpoint gone", triggering a destructive
  self-heal); concurrent connections are capped at 32 and the 33rd is rejected
  with a retry-safe `SESSION_LIMIT_EXCEEDED`; `nargout` is forwarded; a
  truncated result file is `RUNTIME_ERROR` (1), not `INTERNAL_ERROR` (5).
- **Envelope delivery.** The CLI can no longer lose its envelope: a terminal
  that cannot encode Chinese (cp936) gets ASCII-escaped JSON, a broken stdout
  falls back to stderr, and Ctrl+C emits `TIMEOUT` (6) with
  `detail.interrupted = true`.
- **`doctor`** reports this run's live cold-start measurement on the cold path
  instead of a stale baseline median (which under-reported by 2.3× in the
  measured case).
- **`config.json` limits.** `max_arg_bytes` and `max_response_bytes` accept
  `"<n><b|k|kb|m|mb|g|gb>"`; an invalid value is `USAGE_BAD_ARGUMENT` instead of
  being truncated to one byte or silently replaced by the default.
- The `OUTPUT_TOO_LARGE` hint no longer promises a paging primitive the CLI does
  not have. `sparse` is reported as `partial` in the type-mapping table (JSON has
  no sparse type; output direction only).
- `dispatch` keeps the §2.1 priority for the new options: an unknown command is
  reported before `--out-file` / `--out-format` is validated.

### Changed

- **Python >= 3.10 is required** (was >= 3.9). The runtime dependency
  `mcp>=2.3.0` declares `Requires-Python >= 3.10`, so 3.9 could never install it;
  the npm launcher enforces the same floor.
- **`jsonschema` is no longer a runtime dependency.** Only the test suite uses
  it; it now lives in the `test` extra (`pip install 'matlab-cli[test]'`).
  `test_package_layout.py` keeps the dependency list and the actual imports in
  sync in both directions.
- **Stricter on silent misuse** — an explicit exit 2 or 3 where a silent success
  used to be: repeated `--set` names, MATLAB keywords as variable names, empty
  `--batch`, JSON `null` arguments, mixing the two `varargin` forms.
- **Start-up cost.** Backend modules are imported on first use; `shutil`,
  `tempfile`, `hashlib`, `ctypes` and `re` are imported where they are needed;
  `matlab.exe` is looked up the first time it is read rather than for every
  command.

### Performance

- Node launcher: one probe per invocation (previously three spawns), and a
  successful probe is cached in the temp directory — a hit performs no spawn at
  all. Entries are keyed on the interpreter's mtime/size and on how `argv[0]`
  resolves on `PATH`, expire after 30 minutes, and are never written for failed
  probes or missing dependencies (`MATLAB_CLI_NO_PROBE_CACHE=1` bypasses the
  cache). A probe costs about 107–187 ms on the development machine.
- `scan_dir` signature cache: `list` over 3000 `.m` files goes from ~375 ms to
  ~40 ms when nothing changed (signature = path, mtime_ns, size per file;
  freshly written files are never cached).
- Capability-structure fingerprint cache: 4.9 ms → 0.11 ms per fast-path request.
- Session heartbeats (`touch`) no longer `fsync` (−6.9 ms per call on Windows);
  structural registry writes still do.
- One upper-median convention (`core._upper_median`) for doctor and bench.
- The three schema JSON files are stored with LF line endings
  (`tools/gen-schemas.py` writes `newline="\n"`; `.gitattributes` pins
  `schemas/*.json text eol=lf`), so `git diff --check` is clean.

### Verification (2026-12-04, Windows 10, Python 3.12.15)

- Default profile: 978 passed, 60 skipped, 0 failed (1038 tests; 1.7.0 had 712).
  The 60 skips are the same real-MATLAB / perf-guard gated tests as in 1.7.0.
- `python tools/gen-schemas.py --check`: OK for all three schemas.
- `git diff --check`: clean.

## [1.7.0] - 2026-12-01

Full-codebase audit (2026-12-01). Every fix below is locked by
`test/test_audit_fixes.py`. Measured numbers come from the same machine as
`tools/perf-baseline.json` (MATLAB R2026b, Python 3.12.15); the README tables
still quote the 1.6.0 baseline, which is now conservative — re-run
`python tools/measure-latency.py --json out.json --write-baseline` in a quiet
window before refreshing them.

### Fixed

- **Contract**: `session restart` no longer reports failure with exit code 0.
  When one half failed, the merged envelope carried `ok=false` with
  `error=null`, and `dispatch` returned 0 for every non-batch command. The
  exit code is now derived from `error.code` whenever a handler returns
  `ok=false` (a missing `error` is an internal error), and `restart` copies the
  failed half's `error` into the envelope.
- **Contract**: `dispatch` validates the command name before constructing
  `Ctx`, so `matlab-cli <unknown> --cap-dir <missing>` reports
  `USAGE_UNKNOWN_COMMAND` as the §2.1 priority requires (it used to report the
  option error).
- **Input**: arrays of same-key objects (`[{"x":1},{"x":2}]`, the natural
  "list of records" shape) are accepted as arguments. The MATLAB-side decoder
  applied the "top-level args must be a scalar struct" rule to nested field
  values as well and rejected them with `RUNTIME_ERROR`, contradicting the
  `struct/array` row of the type-mapping table (`in+out supported`).
- **Input**: declared-type validation now matches the type-mapping table.
  `logical` declarations accept boolean arrays and `char`/`string`
  declarations accept string arrays (both used to fail with
  `INPUT_SCHEMA_VIOLATION`); types that only exist in the output direction
  (`table`, `timetable`, `categorical`, `datetime`, `duration`, `sparse`,
  `complex`) declared as parameter types are rejected up front with
  `INPUT_TYPE_UNSUPPORTED` instead of failing inside MATLAB after a cold start.
- **Discovery**: a `% comment...` line no longer continues the next line. A
  comment ending in `...` as the last line of a method body swallowed the
  following `end`, so every later method of the class silently disappeared
  from `list`. Text after a real `...` is dropped (MATLAB semantics) and
  `...` inside strings is not a continuation. `_strip_comment` now
  distinguishes the transpose operator from a string opener and handles `''`
  escapes.
- **Sessions**: `session stop` without `--name` only stops sessions in this
  HOME's registry (the most recently used one). It used to stop the last
  entry of `find_matlab()`, which could be the user's own desktop MATLAB that
  happened to call `shareEngine` — with unsaved work. Foreign sessions are
  listed in `error.detail.shared_not_ours` and never touched.
- **Sessions**: `session restart` always starts the replacement in the
  background unless `--hold` is given; it used to inherit the caller's
  options and block forever in the foreground holder loop.
- **Sessions**: the state directory no longer defaults to a fixed directory
  at the root of the machine's D: drive — the author's own machine-specific
  location, which was created on every machine that happened to have a D:
  drive. Default is `%LOCALAPPDATA%\matlab-cli` on
  Windows, `$XDG_STATE_HOME` / `~/.local/state` on Linux and
  `~/Library/Application Support` on macOS; `MATLAB_CLI_HOME` still overrides.
  The per-call `.probe` write/remove is gone: two concurrent processes raced
  on the same file name and the loser silently fell back to a different
  directory, so two CLI processes ended up with different session registries.
- **Sessions**: a queue lock that was just created but whose owner had not
  written its pid yet is no longer treated as stale. The waiter read an empty
  file, failed to parse a pid and deleted the live lock, letting two
  processes believe they both held it. Unparseable lock files are only broken
  after `STALE_LOCK_GRACE_SEC` (2 s); the same grace applies in `heal()`.
- **Engine backend**: with `--timeout` set, a MATLAB-side exception raised by
  the background future was swallowed (`except: return None`) and surfaced as
  "no result file"; the real MATLAB error text is now preserved and the
  dead-session self-heal path can see it.
- **Engine backend**: `start()` no longer spawns `tasklist` when attaching to
  a shared session (the pre/post pid diff is only needed when it starts
  MATLAB), and the first `execute()` no longer repeats the cache refresh that
  `start()` already did.
- **Daemon**: without `--timeout`, the client's execution deadline was an
  undocumented 60 s, so a 90 s call succeeded on `--backend engine` but
  failed with `SESSION_QUEUE_TIMEOUT` on the default fast path. The default is
  now `DEFAULT_EXEC_TIMEOUT_SEC = 3600` and documented in CONTRACT §9.6.
- **Errors**: the `INPUT_TYPE_UNSUPPORTED` hint pointed at a non-existent
  option (`schema --type-mapping`); it now reads `schema --what type-mapping`.
  `INPUT_TOO_LARGE` referenced a non-existent CONTRACT section.
- **Help**: `--help` omitted 12 real options, including `--expr` (the general
  execution entry point), `--set`, `--capture-workspace`, `--args-file`,
  `--human`, `--version`, `--detached`, `--hold`, `--surface`,
  `--auto-session`, `--no-auto-session` and `--exit-after-call`. `--help` now
  lists every option the CLI accepts, and a test keeps the two in sync.
- **Encoding**: `mc_encode` dropped the diagnostics produced while encoding a
  timetable's time column (`DATETIME_AS_STRING` / `DURATION_AS_STRING`).
- **POSIX**: `pid_alive` / `kill_pid` / `matlab_pids` only worked on Windows
  (`tasklist` / `taskkill`); on Linux/macOS `pid_alive` was always `False`,
  which made `heal()` reap nothing while `SessionLock` broke every lock, and
  `spawn_holder` passed Windows-only `creationflags` (a `ValueError` on
  POSIX). POSIX now uses `os.kill(pid, 0)`, `ps`, `pkill` and
  `start_new_session=True`; `system_acp()` returns `None` instead of a
  hardcoded 936. (These POSIX paths follow the standard idioms but have not
  been exercised on a POSIX machine.)
- Minor: `now_iso()` and the batch timestamp use the machine's local timezone
  instead of a hardcoded UTC+8 (offset still included); stale comments that
  called `OUTPUT_TOO_LARGE` an exit-3 error and pointed at the wrong CONTRACT
  section for Service Host; dead code (`scan_dir.seen_ids`, `sys_executable`);
  `holder.log` rotates at 5 MB and `holder_log_tail()` falls back to the
  rotated file; `ctypes` handle types are declared for `OpenProcess` /
  `CreateToolhelp32Snapshot` (handles were truncated to 32-bit ints, so an
  invalid snapshot handle was never detected); the test-suite temp root is
  removed with retries at exit (on Windows the freshly written registry/log
  files were briefly held by antivirus or the search indexer, and
  `rmtree(ignore_errors=True)` silently left empty `home/` stubs behind,
  contrary to the "zero residue in TEMP" acceptance rule).

### Changed

- Envelopes whose compact form exceeds 256 KB are printed as single-line
  compact JSON instead of 2-space-indented JSON (same schema, still valid
  JSON; CLI stdout and MCP `content[0].text` remain byte-identical). Small
  envelopes are unchanged.
- A new warning code `LARGE_INPUT_ECHO` is emitted when the echoed input
  (`input` / `provenance.arguments`) exceeds `max_response_bytes`. The
  response cap only measures `output`, so large arguments used to bypass it
  silently (a 7.9 MB argument list produced a 29.8 MB envelope).

### Performance

- Fast path (daemon): `ensure_path` returns immediately when the capability
  directory and its structural fingerprint are unchanged, instead of paying
  `addpath` ×2 (~30 ms each), `rehash` and a registry write on every request.
  In-process `duration_ms` 135 → 23 ms (-83%), wall clock 335 → ~270 ms
  (n=12–15).
- Daemon transport: the receive loops (server and client) accumulate chunks
  in a list instead of `buf += chunk` plus a full rescan per iteration
  (O(n²) → O(n)): 18 MB message 568 → 22 ms, 60 MB 6.5 s → 77 ms.
- `pid_alive()` uses `OpenProcess` / `GetExitCodeProcess` on Windows and
  `os.kill(pid, 0)` on POSIX instead of spawning `tasklist` (152 ms → ~3 µs
  per call); `heal()` goes from ~0.6 s to milliseconds and no longer spawns
  processes while holding the registry lock.
- `validate_declared_args` classifies arrays with a C-level type-set fast
  path (1e6 numeric argument with a `double` declaration: 226 → 20 ms).
- `datetime` / `duration` arrays are encoded with one vectorised `char()` call
  instead of per-element loops with two `lastwarn()` calls each.
- The npm launcher spawns Python once for the version/dependency probe
  instead of three times (4 spawns per invocation → 2).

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
