# Offline pytest suite

Parametrized pytest tests of the detector's passive helpers, on synthetic inputs only: artifact classification and
validation, evidence-summary metadata, capture decisions and dump-write progress in
[`src/scripts/host/reliability.py`](../../src/scripts/host/reliability.py), and dump-header reports from
[`src/scripts/host/parse-dump-header.sh`](../../src/scripts/host/parse-dump-header.sh). No cluster, VM, guest, network,
credential or real crash dump is used, and nothing is crashed or changed outside a temporary directory.

This suite is separate from [`../run-tests.sh`](../run-tests.sh), which runs the unittest and Bats suites and does not
run this one. This suite collects only the `test--*.py` files in this directory, never the `test_*.py` unittest modules.

## Setup

- Python 3.10 or later with pytest (the only test-only dependency):
  ```bash
  python3 -m venv /tmp/bsod-detector-pytest
  . /tmp/bsod-detector-pytest/bin/activate
  pip install -r apps/bsod-detector/test/pytest/requirements--pytest.txt
  ```
- For the `parser` tests only: `bash`, `jq` and the standard `find`, `sort`, `sed`, `basename` and `dirname`. A missing
  tool skips those tests with a reason.

## Run

From the repository root (the script changes into this directory and sets `PYTHONDONTWRITEBYTECODE=1`):

```bash
bash apps/bsod-detector/test/pytest/run-tests--pytest.sh
```

Equivalent without the script:

```bash
cd apps/bsod-detector/test/pytest && PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -c pytest--offline.ini
```

Run this way, the suite writes no pytest cache and no bytecode into the repository. Temporary directories are kept only
for failed tests (`tmp_path_retention_policy = failed`). A run without `PYTHONDONTWRITEBYTECODE=1` can leave
`__pycache__/` directories here; they are ignored by git and safe to delete.

## Selection

Arguments after the script name go to pytest:

| Goal | Arguments |
|---|---|
| Pure Python tests only (no `bash` or `jq`) | `-m 'not parser'` |
| Only the dump-header parser tests | `-m parser` |
| By name | `-k Classify`, `-k 'Summary and not Unknown'` |
| One file | `test--dump-header.py` |
| One case | `'test--decisions.py::test_MapDisk_MapsTheLibvirtTargetToItsClaim[only-disk]'` |
| List without running | `--collect-only -q` |

| File | Covers |
|---|---|
| `test--artifacts.py` | `Classify`, `ArtifactType`, `validate-artifact` output and `Sha256File` on synthetic PNG, dump, ELF, tar.gz, EVTX, JSON and log files |
| `test--evidence-summary.py` | `write-summary`: required kinds per mode, result files, checksum manifest (hashes, coverage, malformed, empty and duplicate lines), stage errors, skipped symlinks |
| `test--decisions.py` | `decision` outcomes and precedence, `AdvanceProgress`, the `progress-step` state file, `ParseDomstats`, and `map-disk` on the shared samples in [`../fixtures/`](../fixtures/) |
| `test--dump-header.py` (`parser`) | Every code in [`src/data/bugcheck-codes.json`](../../src/data/bugcheck-codes.json), invalid, unknown and truncated dumps, usage errors, the `BSOD_DET__CODES__FILE` override |
| `test--isolation.py` | The isolation rules below (inert self-tests), and that every fixture is registered |

## Isolation

The rules live in [`bsod_fixtures/isolation.py`](bsod_fixtures/isolation.py) and
[`bsod_fixtures/components.py`](bsod_fixtures/components.py). They are checks against accidental process or network use
by this suite and the local scripts it calls, not a security sandbox: code can still reach the operating system in ways
they do not see (for example through `ctypes` or a C extension), so the suite runs only trusted local code.

- `fxtOfflineModuleGuard` (autouse, module scope, so it also covers module-scoped fixtures) refuses, for each whole test
  module:
  - through stand-ins: `subprocess.Popen` (and so `subprocess.run`, `call` and `check_output`), the `os` process
    functions (`system`, `popen`, `fork`, `forkpty`, `posix_spawn`, `posix_spawnp`, exec and spawn), socket `connect`
    and `connect_ex`, `socket.create_connection` and `socket.getaddrinfo`;
  - through an audit hook: the interpreter audit events `subprocess.Popen`, `os.system`, `os.exec`, `os.fork`,
    `os.forkpty`, `os.posix_spawn`, `os.spawn`, `socket.connect`, `socket.getaddrinfo`, `socket.gethostbyname`,
    `socket.gethostbyaddr`, `socket.getnameinfo`, `socket.sendto` and `socket.sendmsg`, which C code raises too (for
    example a raw `_socket` connect).

  Both raise `ExternalAccessBlocked`. That is not an `Exception`, so broad handlers in the code under test cannot absorb
  it. The audit hook stays installed for the rest of the pytest process but does nothing outside a suite module. The
  tests call `reliability.py` in-process, and it uses neither processes nor sockets.
- Every test module requires `fxtOfflineModuleGuard` and `fxtOfflineGuard` by name (`pytestmark`), so a run without
  `conftest.py` (for example `--noconftest`) errors at setup instead of running unguarded.
- `fxtOfflineGuard` (autouse, function scope) gives each test an empty `HOME`, a `KUBECONFIG` that does not exist, and no
  Kubernetes service, proxy or SSH agent variables.
- The only process the suite starts is `parse-dump-header.sh`, through `RunDumpParser`. It runs only while the guard is
  active, for a working directory under pytest's temporary base, with arguments that are `--dir` or paths inside that
  directory after resolving symlinks; the audit hook admits exactly that one argv. Its environment is minimal, and its
  `PATH` holds stubs that record and refuse `oc`, `kubectl`, `virtctl`, `virsh`, `guestfish`, `ssh`, `scp`, `sftp`,
  `curl`, `wget`, `nc`, `ncat`, `socat`, `pwsh` and `powershell`, followed by links to exactly the eight tools listed
  under Setup (with `python3`); a recorded call fails the test. There is no general command fixture.
- `reliability.py` is imported from its file and its commands run in-process; importing it runs nothing.
- The self-tests in `test--isolation.py` are inert, so a missing guard makes them fail without starting a process or
  opening a socket: a stand-in is recognized by inspection before it is called, the subprocess helpers run only with
  `Popen` recognized as the stand-in and its real backend replaced by a sentinel, the audit hook is driven by synthetic
  `sys.audit` events (which perform no operation), and the parser refusals run with its process start replaced by a
  sentinel.
- All inputs are built by [`bsod_fixtures/artifacts.py`](bsod_fixtures/artifacts.py) (headers, chunk CRCs and ELF
  program headers only) or read from the shared samples in `../fixtures/`.

## Fixtures

| Fixture | Scope | Gives |
|---|---|---|
| `fxtOfflineModuleGuard` | module, autouse | The process and network refusals above |
| `fxtOfflineGuard` | function, autouse | The per-test environment above |
| `fxtEvidenceDir` | function | An empty run directory under `tmp_path` |
| `fxtArtifacts` | function | `ArtifactFactory` writing synthetic artifacts into `fxtEvidenceDir` |
| `fxtReliability` | module | `reliability.py` as a module |
| `fxtRunReliability` | function | `(argList) -> (exit status, JSON output)` for one `reliability.py` command |
| `fxtSampleFile` | function | `(name) -> path` of a read-only sample in `../fixtures/` |
| `fxtDumpParser` | function | `(argList, codesFile=None) -> (exit status, report, stderr)` through `RunDumpParser` |

## Conventions

- Configuration: [`pytest--offline.ini`](pytest--offline.ini) (`testpaths` this directory, `python_files = test--*.py`,
  `--import-mode=importlib`, no cache provider, strict markers and configuration, warnings are errors). Register any
  new marker there.
- [`conftest.py`](conftest.py) registers every `fxt*` fixture of the modules listed in `bsod_fixtures.FIXTURE_MODULES`,
  for this directory only; add a new fixture module to that list.
- Naming follows the team Best Practices: test files `test--<area>.py`, tests `test_<Subject>_<ExpectedBehavior>`,
  fixtures `fxt<Name>`, helper functions in PascalCase, variables in camelCase, single-quoted strings.
- New tests use synthetic inputs and the fixtures above. Do not add tests that need a cluster, VM, guest, network,
  credentials or a real dump, or that start any other process.
