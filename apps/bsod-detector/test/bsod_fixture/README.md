# BSOD Detector Fixture (`fxtBSODdet`)

`fxtBSODdet` lets a pytest test run one passive watch of the BSOD detector pipeline against one explicitly named,
dedicated test VM that the operator has authorized. It runs the existing entry point
[`bsod-runner.sh`](../../src/scripts/bsod-pipeline/bsod-runner.sh) with `--mode watch` and returns where the run's
evidence is and what its summary says. It watches only: it injects nothing, sends no guest command of its own, and
adds no VM lifecycle action. The runner, preflight and watcher keep their documented behaviour (see
[the runner README](../../src/scripts/bsod-pipeline/README.md)).

The fixture is opt-in twice: the operator names the one authorized target in an environment variable, and the test
names the same target in its configuration. Nothing runs when the module is imported, when tests are collected, or when
the fixture is set up or torn down; the runner starts only when the test calls `Watch()`.

## Layout

| Path | Content |
|---|---|
| [`libs/bsoddet.py`](libs/bsoddet.py) | `fxtBSODdet`, the `BSODdet` runner wrapper, its configuration and result types |
| [`libs/__init__.py`](libs/__init__.py) | `FIXTURE_MODULES`, the modules whose `fxt*` fixtures [`../pytest/conftest.py`](../pytest/conftest.py) registers |
| `libs/isolation.py`, `libs/artifacts.py`, `libs/components.py` | The offline suite's fixtures (see [`../pytest/README.md`](../pytest/README.md)) |

## Sequence

This is the canonical sequence of a watch run started by `fxtBSODdet`; the other READMEs link here.

| Participant | File |
|---|---|
| Opt-in test, `fxtBSODdet` | a consuming pytest test and [`libs/bsoddet.py`](libs/bsoddet.py) |
| `bsod-runner.sh` | [`../../src/scripts/bsod-pipeline/bsod-runner.sh`](../../src/scripts/bsod-pipeline/bsod-runner.sh) |
| `preflight-rhov.sh` | [`../../src/scripts/host/preflight-rhov.sh`](../../src/scripts/host/preflight-rhov.sh) |
| `bridge--host-guest.py` | [`../../src/scripts/host/bridge--host-guest.py`](../../src/scripts/host/bridge--host-guest.py) |
| Guest validator | [`../../src/scripts/guest/validate-crash-settings.ps1`](../../src/scripts/guest/validate-crash-settings.ps1) with [`../../src/data/crash-control.json`](../../src/data/crash-control.json); see the [guest README](../../src/scripts/guest/README.md#guest-agent-communication) |
| `bsod-watcher.sh` | [`../../src/scripts/host/bsod-watcher.sh`](../../src/scripts/host/bsod-watcher.sh) |
| `extract--guest-os--crash-info.sh` | [`../../src/scripts/host/extract--guest-os--crash-info.sh`](../../src/scripts/host/extract--guest-os--crash-info.sh) |

```mermaid
sequenceDiagram
    autonumber
    participant T as Opt-in test
    participant F as fxtBSODdet
    participant R as bsod-runner.sh
    participant P as preflight-rhov.sh
    participant B as bridge--host-guest.py
    participant G as Guest validator
    participant W as bsod-watcher.sh
    participant X as extract--guest-os--crash-info.sh
    T->>F: set up (configuration only, nothing starts)
    T->>F: bsodDet.Watch()
    F->>F: check that BSOD_DET__FXT__WATCH_TARGET names exactly ns/vm, then the target and settings
    alt any check fails
        F-->>T: WatchRefused, nothing started
    else all checks pass
        F->>R: bsod-runner.sh --mode watch, fixed environment
        R->>R: validate settings, create the run directory
        R->>P: preflight
        P->>B: agent ping
        P->>B: psfile validate-crash-settings.ps1 with crash-control.json
        B->>G: upload both to C:\Windows\Temp, run the validator
        G->>G: compare the live crash settings and page file with crash-control.json (read-only)
        G-->>B: one JSON validation result
        B-->>P: validation result
        P->>B: read-only path and dump-inventory checks
        alt a preflight check fails, for example settings that do not match crash-control.json
            P-->>R: non-zero exit, the guest's settings unchanged
            R->>R: report that preflight failed and exit non-zero, the watcher is never started
        else preflight succeeds
            P-->>R: recovery-metadata.json
            R->>W: start the watcher
            W->>B: agent ping
            W-->>R: watcher-ready with this run's ID
            R->>R: report the watcher armed
            loop until a crash happens on its own, or the armed deadline
                W->>B: agent ping (read-only)
            end
            alt a natural crash is detected
                W->>W: capture evidence, stop the VM (existing recovery)
                W->>X: offline extraction of guest files
                W->>W: write evidence-summary.json
                W-->>R: exit status
                R->>R: check this run's summary and that the VM is Stopped
                Note over R,W: VM left Stopped, evidence retained,<br/>VM and disks neither deleted nor restarted
            else the armed deadline expires without a crash
                W->>W: record a detection stage error, write evidence-summary.json (not ok)
                W-->>R: exit 1, the VM is not stopped
            end
        end
        alt the runner ends within timeoutSec
            R-->>F: exit status
        else timeoutSec expires first
            F->>R: TERM (the runner stops preflight or the watcher), KILL after the grace period
            R-->>F: exit status
        end
        F->>F: find this run's directory, read its evidence-summary.json when present
        F-->>T: WatchResultBSODdet with the exit status, run directory, summary and isPassed
    end
```

The diagram shows the passive path only. If detection is ambiguous or a capture step fails, the watcher exits without
stopping the VM. When preflight fails, the run directory exists but holds no evidence summary, so `summary` is `None`.
Preflight's and the runner's other effects (PVCs, a probe Pod, a best-effort domain patch and pre-crash copies) are
listed under the runner README's [Effects](../../src/scripts/bsod-pipeline/README.md#effects); the host README's
[Execution Flow](../../src/scripts/host/README.md#execution-flow-passive-watch) lists each helper's steps.

## Prerequisites

- A dedicated, disposable Windows test VM that the operator has authorized for this run, prepared as the runner README
  [Prerequisites](../../src/scripts/bsod-pipeline/README.md#prerequisites) describe, and the host tools the runner and
  its helpers need (`oc`, `virtctl`, `jq`, `skopeo` unless a pinned recovery image is given, and others listed there).
  The fixture checks none of them and installs nothing.
- An existing evidence directory (absolute path, not a symlink) on the validated evidence storage.
- Cluster access as the runner expects it: the fixture passes the inherited environment through unchanged apart from
  the `BSOD_*` settings described below, and never reads, sets or logs credentials.

## Opt-in and Configuration

1. The operator authorizes exactly one target for the session:
   `BSOD_DET__FXT__WATCH_TARGET=<namespace>/<vm>`.
2. The test names the same target through indirect parametrization, and calls `Watch()`:

```python
import pytest


@pytest.mark.parametrize('fxtBSODdet', [{
    'ns': 'bsod-test', 'vmName': 'win-test-vm', 'evidenceDir': '/srv/bsod-evidence', 'armedTimeoutSec': 3600,
}], indirect=True)
def test_WatchAuthorizedVm(fxtBSODdet):
    result = fxtBSODdet.bsodDet.Watch()
    assert result.runId is not None, result.logPath
```

The names above are examples. Register the fixture in the consuming suite's top-level `conftest.py` with
`pytest_plugins = ('bsod_fixture.libs.bsoddet',)` and `apps/bsod-detector/test` on its `pythonpath`; importing the
package sets `sys.dont_write_bytecode` for that pytest process. The offline suite in [`../pytest/`](../pytest/README.md)
never runs the runner: its isolation refuses every process, and its tests use an inert stand-in.

| Key | Required | Meaning |
|---|---|---|
| `ns`, `vmName` | yes | The target VM, two Kubernetes DNS labels; with the opt-in they must form exactly `<ns>/<vmName>` |
| `evidenceDir` | yes | Existing, readable and writable evidence directory, passed as `BSOD_DET__EVIDENCE__DIR`, so the runner never creates its default `${HOME}/bsod-evidence` |
| `armedTimeoutSec` | no | Watch deadline, 1 to 86400 seconds, passed as `BSOD_DET__ARMED__TIMEOUT` (default 3600) |
| `timeoutSec` | no | The fixture's bound for the whole run, more than `armedTimeoutSec` and at most 97200 seconds (default: `armedTimeoutSec` + 10800, above the runner's and watcher's own step bounds; only the watcher's memory-dump download has no hard limit) |
| `recoveryImage` | no | Digest-pinned recovery image, passed as `BSOD_DET__RECOVERY__IMAGE`; empty: the runner's own lookup |

`Watch(**overrides)` takes the same keys for one call; an unknown key raises `TypeError`. Before anything starts,
`Watch()` raises `WatchRefused` when the opt-in is missing or names another target, or a value is missing or outside the
bounds above.

The runner gets exactly `bsod-runner.sh --mode watch`: a fixed path and argument list, no shell and no other option.
Its environment is the inherited one with every `BSOD_*` variable (the opt-in included) and the bash startup settings
`BASH_ENV`, `ENV`, `SHELLOPTS`, `BASHOPTS` and exported functions removed, and only `BSOD_DET__NAMESPACE`,
`BSOD_DET__VM__NAME`, `BSOD_DET__ARMED__TIMEOUT`, `BSOD_DET__EVIDENCE__DIR` and, when given, `BSOD_DET__RECOVERY__IMAGE`
set. Every other runner setting keeps its documented default and cannot be changed through the fixture.

## Lifecycle and Results

- Setup builds the fixture object from the configuration; there is no teardown. The fixture never starts, stops,
  restarts or deletes the VM or its disks, and restores nothing.
- `Watch()` blocks until the runner exits. The VM may be stopped only by the watcher's existing recovery after a crash
  that happened on its own; it is then left Stopped and the evidence is retained, as the runner documents. Without a
  crash before the deadline the run fails and the VM is not stopped.
- If `timeoutSec` expires first, the fixture sends TERM to its own runner process, whose existing handler stops
  preflight or the watcher (each removes only its own temporary state), and sends KILL after 3900 more seconds: the
  watcher acts on TERM after its current step, the longest of which is the offline extraction (3600 s by default). A
  KILL is reported as `isKilled` and can leave preflight or the watcher running until their own bounds. If the wait is
  interrupted (for example by `KeyboardInterrupt`), the fixture does the same and re-raises.
- Watch one target with one `Watch()` call at a time: the opt-in covers the whole session, so do not run such tests in
  parallel against the same VM.
- `Watch()` returns a `WatchResultBSODdet`:

| Field | Meaning |
|---|---|
| `exitCode` | The runner's exit status (negative: ended by that signal); see the runner README [Troubleshooting](../../src/scripts/bsod-pipeline/README.md#troubleshooting) |
| `isTimedOut` | The fixture's bound expired and it signalled the runner |
| `isKilled` | The runner was still running after TERM and the grace period, and was killed |
| `runId`, `outDir` | This run's ID and `<evidenceDir>/<runId>`, found by the runner's process ID; `None` when the runner created none, or when more than one matches (for example on evidence storage shared with another host's runner of the same process ID) |
| `summary` | This run's parsed `evidence-summary.json`, or `None` when it is absent, a symlink or unreadable |
| `logPath` | The runner's combined output, `bsod-runner--<n>.log` in the test's `tmp_path` |
| `isPassed` | The runner exited 0 within the bound and the summary reports `ok: true` for this run |

## Tests

[`../pytest/test--bsoddet.py`](../pytest/test--bsoddet.py), in the offline suite, covers registration, setup without
any start and the absence of a teardown, the opt-in for exactly the configured target, target and setting bounds, the
exact runner path, arguments and environment (inherited `BSOD_*` and bash startup settings removed), a non-executable
runner and a failed start, result handling (this run's directory only, passing, failing and unproven runs, symlinked
summaries), the timeout, kill and interruption paths, and one output file per call. Every process start goes to an
inert stand-in (without one, the suite's guard refuses it), and bsod-runner.sh is only read as text.

## Limitations

- No live run is part of these tests: they show what the fixture passes to the runner and how it reads the result,
  not the pipeline's behaviour on a cluster.
- Runner settings other than those in the configuration table cannot be changed through the fixture.
- After a KILL, or when the watcher's unbounded memory-dump download is slow, the runner's helpers can outlast
  `Watch()`.
- On evidence storage shared with other hosts, another host's runner with the same process ID could be taken for this
  run when this runner created no directory; `isPassed` is not affected, since it requires exit status 0.

## Differences from lp-chaos

The naming (`fxtBSODdet`, `BSODdet.Watch()`, `FxtObjBSODdet`), the frozen configuration and result objects, the
indirect-parametrization configuration and this guide's organization follow
[redhat-chaos/lp-chaos pull request #16](https://github.com/redhat-chaos/lp-chaos/pull/16) at
`5631973241a18c3e69fd45598ef657e6d8635d56`, adapted rather than copied:

- It runs the pipeline entry point `bsod-runner.sh --mode watch` instead of calling the watcher directly, and takes no
  extra watcher options, environment overrides or `KUBECONFIG`.
- Watching needs the operator's opt-in for exactly the configured target, and every value is bounded and checked before
  the runner starts.
- It installs nothing: it uses the scripts of this repository checkout.
- It bounds the run and reports a timeout, and finds this run's directory from the runner's process ID instead of
  passing its own run ID.
