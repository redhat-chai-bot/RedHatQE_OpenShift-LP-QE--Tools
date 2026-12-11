# Offline pytest suite

Parametrized pytest tests of the detector's passive helpers, on synthetic inputs only: artifact classification and
validation, evidence-summary metadata, capture decisions and dump-write progress in
[`src/scripts/host/reliability.py`](../../src/scripts/host/reliability.py), and the opt-in `fxtBSODdet` fixture with an
inert process stand-in. No cluster, VM, guest, network, credential, real crash dump or child process is used, and
nothing is crashed or changed outside a temporary directory.

This suite is separate from [`../run-tests.sh`](../run-tests.sh), which runs the unittest and Bats suites and does not
run this one. This suite collects only the `test--*.py` files in this directory, never the `test_*.py` unittest modules.

## Setup

- Python 3.10 or later with pytest (the only test-only dependency):
  ```bash
  python3 -m venv /tmp/bsod-detector-pytest
  . /tmp/bsod-detector-pytest/bin/activate
  pip install -r apps/bsod-detector/test/pytest/requirements--pytest.txt
  ```
- The runtime the suite tests, from pull requests that may not be merged on your branch yet: `reliability.py` as
  changed by #38, `bsod-runner.sh` (#64), `bsod-watcher.sh` (#63, read as text), `validate-crash-settings.ps1` (#8)
  with the `crash-control.json` of #57, and two integration changes that only #66 carries (`bsod-runner.sh` starting
  `bsod-watcher.sh` with `--ready-file`, and `write-summary` refusing `intentional-rhov`). Without them, the cases that
  need them fail instead of being skipped; `test--isolation.py`, `test--removed-paths.py` and `test--extraction.py` need
  none of them.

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
`__pycache__/` directories here and under `../bsod_fixture/`; they are ignored by git and safe to delete.

## Selection

Arguments after the script name go to pytest:

| Goal | Arguments |
|---|---|
| By name | `-k Classify`, `-k 'Summary and not Unknown'` |
| One file | `test--decisions.py` |
| One case | `'test--decisions.py::test_MapDisk_MapsTheLibvirtTargetToItsClaim[only-disk]'` |
| List without running | `--collect-only -q` |

| File | Covers |
|---|---|
| `test--artifacts.py` | `Classify`, `ArtifactType`, `validate-artifact` output and `Sha256File` on synthetic PNG, dump, ELF, tar.gz, EVTX, JSON and log files, the read-only check of the offline extraction archive (complete, partial, empty, unsafe, linked, corrupt and truncated archives, and its member list against the extractor's file map, read as text), and the representative run directory: exactly its 13 top-level regular files with their kinds and formats, the archives read in memory, the pipeline log and the run-ID readiness marker, and each name's producer (read as text) |
| `test--evidence-summary.py` | `write-summary`: required kinds per mode (natural and snapshot recovery; unknown modes are refused), the extraction archive listed under the name of the partition it was copied from (`sda2`, `sda3`, `sda4`) and a partial archive rejected, checksum manifest (hashes, coverage, malformed, empty and duplicate lines), stage errors, skipped symlinks |
| `test--decisions.py` | `decision` outcomes and precedence, `AdvanceProgress`, the `progress-step` state file, `ParseDomstats`, and `map-disk` on the shared samples in [`../fixtures/`](../fixtures/) |
| `test--isolation.py` | The isolation rules below (inert self-tests), and that every fixture is registered |
| `test--bsoddet.py` | The opt-in `fxtBSODdet` fixture with an inert process stand-in: registration, no start at setup and no teardown, the opt-in for exactly the configured target, target and setting bounds, the exact `bsod-runner.sh` path, arguments and environment (inherited `BSOD_*` and bash startup settings removed), a non-executable runner and a failed start, result, timeout, kill and interruption handling |
| `test--guest-configuration.py` | `configure--OS.ps1`, read as text only: its CrashControl values and types, registry keys, page-file rule and removed values agree with `crash-control.json` and the validator's rules; its documented task bits and JSON result; it never restarts Windows |
| `test--extraction.py` | `extract--guest-os--crash-info.sh`, read as text only: the Stopped check comes before the `virtctl guestfs` helper, and every guestfish call opens the disk read-only with an allow-listed command set |
| `test--removed-paths.py` | Paths removed by merged base pull requests stay removed, and no current code, test or data file refers to them |

### Coverage of merged base pull requests

How the changes of public pull requests #60, #10, #19, #2 and #3 appear on this branch and which offline tests cover
them. Nothing from them is re-imported: removed files stay removed, and only current, passive behaviour is tested.

| Pull request | On this branch | Offline coverage |
|---|---|---|
| #60, merged into #10's branch, and #10: `configure--OS.ps1` replaces `golden-image-pre-reboot.ps1` and `golden-image-post-reboot.ps1`; guest README | `src/scripts/guest/configure--OS.ps1`, byte-identical to both pull requests' version; the two old scripts are absent | `test--guest-configuration.py` and `test--removed-paths.py`. Not covered: running the script (PowerShell configuration, downloads, driver and agent installation) |
| #19: removes `apps/bsod-detector/archieve/` and `image/container/bsod-detector/` (58 files) | All 58 files are absent | `test--removed-paths.py` (both directories absent, no reference from code, tests or data) |
| #2: adds `extract--guest-os--crash-info.sh` and the recovery and mapping unittests, removes `extract-crash-info.sh` | The extractor (since changed by #3 and later pull requests), `test_recovery.py`, `test_recursive_mapping.py`; `extract-crash-info.sh` is absent. Its fixtures, container files, `test_container_contract.py` and `watch-crash.sh` were removed later | `test_recursive_mapping.py` (mapping, read-only copies, existing outputs), `test--artifacts.py` (file map, archive layout), `test--extraction.py` and `test--removed-paths.py`. `test_recovery.py` stays as it is, with its pre-existing failures from extractor changes; its superseded expectations (for example JSON stubs and checksum manifests) are not added again |
| #3: the extractor manages its helper with `virtctl guestfs` and drops the guestfs Pod fixtures | Helper lifecycle in the extractor; the fixtures are absent | `test_guestfs_lifecycle.py` and `test_recursive_mapping.py` (lifecycle, no adoption of a foreign Pod, cleanup, with mocks; not duplicated here) and `test--removed-paths.py` |

## Isolation

The rules live in [`../bsod_fixture/libs/isolation.py`](../bsod_fixture/libs/isolation.py). They are checks against
accidental process or network use by this suite and the code it calls, not a security sandbox: code can still reach the
operating system in ways they do not see (for example through `ctypes` or a C extension), so the suite runs only trusted
local code.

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
- The suite starts no process. The guard has no exemption for any command, argv or path. The only fixture that can
  start one, `fxtBSODdet`, starts `bsod-runner.sh` only when an opt-in test calls `Watch()`; here every such start
  goes to an inert stand-in (`test--bsoddet.py`), and a real one would be refused.
- `reliability.py` is imported from its file by
  [`../bsod_fixture/libs/components.py`](../bsod_fixture/libs/components.py) and its commands run in-process;
  importing it runs nothing.
- The self-tests in `test--isolation.py` are inert, so a missing guard makes them fail without starting a process or
  opening a socket: a stand-in is recognized by inspection before it is called, the subprocess helpers run only with
  `Popen` recognized as the stand-in and its real backend replaced by a sentinel, and the audit hook is driven by
  synthetic `sys.audit` events (which perform no operation).
- All inputs are built by [`../bsod_fixture/libs/artifacts.py`](../bsod_fixture/libs/artifacts.py) (headers, chunk
  CRCs and ELF program headers only) or read from the shared samples in `../fixtures/`. The exceptions are scripts
  read as text only (never run) to check contracts: the extractor's file map and the producers' run-directory paths
  (`test--artifacts.py`), and the runner's interface (`test--bsoddet.py`).

## Fixtures

The reusable fixtures and their helpers have one source, the `bsod_fixture.libs` package in
[`../bsod_fixture/libs/`](../bsod_fixture/libs/) (`isolation.py`, `artifacts.py`, `components.py`, `bsoddet.py`).

| Fixture | Scope | Gives |
|---|---|---|
| `fxtOfflineModuleGuard` | module, autouse | The process and network refusals above |
| `fxtOfflineGuard` | function, autouse | The per-test environment above |
| `fxtEvidenceDir` | function | An empty run directory under `tmp_path` |
| `fxtArtifacts` | function | `ArtifactFactory` writing synthetic artifacts into `fxtEvidenceDir`, one at a time or as the representative run (`RepresentativeRun()`) |
| `fxtReliability` | module | `reliability.py` as a module |
| `fxtRunReliability` | function | `(argList) -> (exit status, JSON output)` for one `reliability.py` command |
| `fxtSampleFile` | function | `(name) -> path` of a read-only sample in `../fixtures/` |
| `fxtBSODdet` | function | `FxtObjBSODdet` whose `bsodDet.Watch()` runs `bsod-runner.sh --mode watch` for an opted-in target only; setup starts nothing (see [`../bsod_fixture/README.md`](../bsod_fixture/README.md)) |

`RepresentativeRun()` writes a fixture contract for one passive run directory (named after its run ID): the
12 files the runner, preflight, watcher and extractor write before the summary, which `write-summary` adds as the
13th. `test--artifacts.py` holds them to exactly `bsod-screenshot.png`, `domain-bsod.xml`, `evidence-summary.json`,
`guest-fs--crash-info--sda3.tgz`, `host-signals.json`, `launcher-compute.log`, `pre-bsod-domain.xml`,
`recovery-metadata.json`, `stage-errors.jsonl`, `vmi-spec.json`, `vm-memory.elf.tar.gz`, `watcher.log` and
`watcher-ready`, all regular files. The Windows dump copy is a small inert PAGEDU64 header inside the extraction
archive (laid out as `tar zc -C <dir> ./` writes it), never a top-level file, and the memory capture is a separate
synthetic ELF core archive. This is a fixture contract, not a claim that every real run writes all 13 entries or no
optional artifact.

## Conventions

- Configuration: [`pytest--offline.ini`](pytest--offline.ini) (`testpaths` this directory, `pythonpath` its parent so
  `bsod_fixture.libs` imports, `python_files = test--*.py`, `--import-mode=importlib`, no cache provider, strict
  markers and configuration, warnings are errors). Register any new marker there.
- [`conftest.py`](conftest.py) registers every `fxt*` fixture of the modules listed in
  `bsod_fixture.libs.FIXTURE_MODULES`, for this directory only; add a new fixture module to `../bsod_fixture/libs/`
  and to that list. When pytest is pointed at a parent directory (which does not read `pytest--offline.ini`),
  `conftest.py` adds the same `..` directory to the import path itself, so such a run of the unittest modules is
  unchanged.
- Naming follows the team Best Practices: test files `test--<area>.py`, tests `test_<Subject>_<ExpectedBehavior>`,
  fixtures `fxt<Name>`, helper functions in PascalCase, variables in camelCase, single-quoted strings.
- New tests use synthetic inputs and the fixtures above. Do not add tests that need a cluster, VM, guest, network,
  credentials or a real dump, or that start any process.
