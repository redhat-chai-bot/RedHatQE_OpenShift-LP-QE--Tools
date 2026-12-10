# BSOD Pipeline Runner

`bsod-runner.sh` is the entry point that chains the host helpers for one passive evidence run against one disposable
RHOV test VM: `../host/preflight-rhov.sh`, then `../host/bsod-watcher.sh` (which also runs the offline extraction).
Both reach the guest only through `../host/bridge--host-guest.py`; the runner itself sends no guest command. Apart from
input validation, two pre-crash copies, a best-effort domain patch and the final checks, the work is done by those
helpers; see [`../host/README.md`](../host/README.md) for their details.

Run `bsod-runner.sh --help` for the exact options and environment variables.

## Passive Only

The runner only watches: it injects nothing, deletes no dumps and waits for a crash that happens on its own, for
`BSOD_DET__ARMED__TIMEOUT` seconds (unset or empty: 3600, never prompted for). Preflight's guest checks and the domain
patch still apply (see [Effects](#effects)). `--mode watch` is optional and keeps working; nothing is prompted for, on
a terminal or not, and piped input is never read.

Before any check, lookup or call, the runner refuses any mode other than `watch`, positional arguments, and a non-empty
`BSOD_DET__CONFIRM_TARGET` or `BSOD_DET__GUEST_AGENT__BIN`, settings it does not support (an empty value counts as
unset); such a request never turns into a watch run.

The runner passes its deadline to the watcher as `BSOD_DET__TIMEOUT__ARMED` and refuses a caller's different value of
that name. Preflight sends every guest call, including the read-only crash-settings validation, through
`bridge--host-guest.py`, which adds no execution-policy override: a guest policy that blocks the validator stops the
run.

## Prerequisites

- **Target VM**: a disposable Windows test VM whose crash and stop are acceptable, with `runStrategy: Manual`, a
  Running VMI with exactly one running virt-launcher Pod, a responding QEMU guest agent, a Block-mode system-disk PVC
  with a storage class and size, and the crash dump settings and page file described in
  [`../guest/README.md`](../guest/README.md) (set with `configure--OS.ps1`; preflight only checks them).
- **Storage**: a VolumeSnapshot API and a snapshot class (`BSOD_DET__SNAPSHOT__CLASS`, default
  `ocs-storagecluster-rbdplugin-snapclass`) whose driver matches the system disk's provisioner.
- **Host tools**: `bash`, `oc` (logged in to the cluster), `jq`, `python3`, `timeout`, `setsid`, `findmnt`,
  `realpath`, `sha256sum`, `sync`, and `virtctl` with the `memory-dump`, `vmexport`, `vnc`, `stop` and `guestfs`
  commands. Preflight (and, for `setsid`, the watcher) stops when a required tool is missing. Without
  `BSOD_DET__RECOVERY__IMAGE`, the runner also needs `skopeo` with read access to `quay.io`.
- **Cluster access**: preflight checks the RBAC it relies on with `oc auth can-i` in the VM's namespace, including the
  `pods/portforward` permission the memory-dump download needs. The watcher and extraction also request memory dumps,
  create and delete VirtualMachineExports, take VNC screenshots, stop the VM and run a `virtctl guestfs` helper Pod;
  preflight does not check those other permissions.
- **Evidence directory**: `BSOD_DET__EVIDENCE__DIR` must be an existing directory, not a symlink; it does not have to
  be a mount point. When it is unset or empty, the runner uses `${HOME}/bsod-evidence` (`HOME` must be absolute),
  which it creates (mode 0700) when nothing is there yet. A symlink or file at the default is refused, and an explicit
  directory is never created. Preflight checks the filesystem that contains it
  (`findmnt -T`): not `overlay`, `tmpfs`, `ramfs` or `rootfs`, a network filesystem for evidence kind `network`, and at
  least `BSOD_DET__EVIDENCE__MIN_FREE_GIB` (default 20) GiB free.
- **Recovery image**: preflight and the watcher always receive a digest-pinned reference. A digest-pinned
  `BSOD_DET__RECOVERY__IMAGE` (`IMAGE[:TAG]@sha256:<64 hex digits>`) is used as given, without a lookup; any other
  value is refused. When it is unset or empty, the runner resolves `quay.io/konveyor/oadp-vmfr-access:latest` once per run with
  `skopeo inspect` (bounded by `BSOD_DET__RECOVERY__RESOLVE_TIMEOUT`, default 60 seconds) and passes
  `quay.io/konveyor/oadp-vmfr-access:latest@<digest>` to both. A failed or timed-out lookup, or an answer that is not
  a `sha256:` digest, stops the run before the run directory is created; the unpinned tag is never used. skopeo uses
  its usual registry configuration and certificate verification; the runner adds no credentials. The runner keeps the
  digest out of its own shell trace, which shows `<image>@sha256:<not traced>` instead; error messages, the reference
  preflight and the watcher receive, and `recovery-metadata.json` keep the full digest, and preflight and the watcher
  still trace it.

Before it creates the run directory or contacts the cluster or guest, the runner checks its arguments and refuses
unsupported settings, then checks that the namespace, VM, snapshot class and memory-dump PVC names are
Kubernetes DNS labels, the evidence volume kind and storage ID, the timeouts, the digest of an explicit recovery image,
and that the evidence directory exists and is not a symlink (or, for the default, that nothing is there yet); it then
resolves the default recovery image when no explicit one is set, and only after that creates a missing default.

## Passive Watch Usage

```bash
export BSOD_DET__NAMESPACE=<namespace> BSOD_DET__VM__NAME=<disposable-test-vm>
export BSOD_DET__ARMED__TIMEOUT=7200   # optional: seconds to stay armed (unset or empty: 3600)
bash src/scripts/bsod-pipeline/bsod-runner.sh --mode watch
```

Run from `apps/bsod-detector/`. The runner prints `watcher armed for <namespace>/<vm> (run <runId>)` once the watcher
has published readiness, then waits. Run the workload under test as usual; the runner does not interact with it.

`SIGINT` (Ctrl-C, exit status 130) or `SIGTERM` (143) ends the runner. A running preflight or watcher is asked to stop
at once: preflight deletes its probe Pod, and the watcher finishes its current step, removes only its own temporary
state and never deletes evidence. A signal that arrives during another step takes effect when that step returns; each
of those steps ends within 95 seconds (its timeout plus a 5-second kill grace).

## Effects

- Creates the run directory `<evidence mount>/<runId>/` (mode 0700), and with an unset or empty
  `BSOD_DET__EVIDENCE__DIR` first `${HOME}/bsod-evidence` (mode 0700) when it is missing. The helpers create their own
  temporary host files under `TMPDIR` or `/tmp` and normally remove them.
- Preflight runs and deletes a temporary recovery-image probe Pod, and creates the memory-dump PVC
  (`BSOD_DET__MEMORY__DUMP_PVC`, default `<vm>-memdump`) and the evidence PVC (`BSOD_DET__EVIDENCE__STORAGE_ID`)
  when they are missing; neither PVC is deleted afterwards. It installs nothing on the guest: an unresponsive QEMU
  guest agent stops the run. It uploads the read-only `validate-crash-settings.ps1` and `crash-control.json` to
  `C:\Windows\Temp` (left there), checks without changing anything that the guest's crash settings and page file match
  `crash-control.json`, and stops when they do not. It also checks, read-only, that the guest's dump directory exists
  and records an existing `C:\Windows\MEMORY.DMP`, so a dump written later can be told apart.
- Best effort, inside the virt-launcher Pod: hot-adds a `pvpanic-pci` device and persists `on_crash=preserve` in the
  libvirt definition. A failure only leaves a `WARN:` line in the trace.
- On a detected crash the watcher captures a screenshot, writes a memory dump to the memory-dump PVC and downloads it
  through a VirtualMachineExport (deleted afterwards), stops the VM and extracts guest files offline through a
  `virtctl guestfs` helper Pod, within `BSOD_DET__TIMEOUT__RECOVERY` (default 3600 s). A run passes only if the
  extraction leaves one complete new `guest-fs--crash-info--<partition>.tgz`. The watcher never restarts the VM, so it
  is left Stopped; the runner never starts it. If detection is ambiguous or a capture step fails, the watcher exits
  without stopping the VM.
- If no crash happens before `BSOD_DET__ARMED__TIMEOUT`, the run fails (exit status 1) and the VM is not stopped.

## Artifacts

All files are in `<evidence mount>/<runId>/`. The runner itself writes:

| File | Content |
|---|---|
| `pre-bsod-domain.xml` | libvirt domain XML before the crash (removed again if the copy fails) |
| `vmi-spec.json` | VMI object before the crash (removed again if the copy fails) |

The helpers write `recovery-metadata.json` (preflight), `watcher-ready`, `watcher.log`, `stage-errors.jsonl`,
`evidence-summary.json` and the captured evidence (watcher and extraction); see
[Evidence Directory Contents](../../../README.md#evidence-directory-contents). A run passes only when the watcher exits
0, `evidence-summary.json` reports `ok: true` for this run ID, and the VM is Stopped.

## Troubleshooting

| Exit status or message | Meaning and next step |
|---|---|
| 2 with the usage text | An unsupported `--mode`, a positional argument or an unknown option. Run without arguments or with `--mode watch`. |
| `is not supported by this script; unset it` | `BSOD_DET__CONFIRM_TARGET` or `BSOD_DET__GUEST_AGENT__BIN` is set; unset it. Nothing was checked or called. |
| `must identify the disposable RHOV test VM` | `BSOD_DET__NAMESPACE` or `BSOD_DET__VM__NAME` is unset or not a DNS label. |
| `must be positive integers` or `must be a positive integer` | Timeouts are whole seconds greater than zero. |
| `BSOD_DET__TIMEOUT__ARMED (...) differs from the watcher deadline` | Unset `BSOD_DET__TIMEOUT__ARMED`, or give it the same value; the runner's deadline is `BSOD_DET__ARMED__TIMEOUT`. |
| `must be digest-pinned` | Use `IMAGE[:TAG]@sha256:<64 hex digits>` in `BSOD_DET__RECOVERY__IMAGE`, or unset it to use the current digest of `quay.io/konveyor/oadp-vmfr-access:latest`. |
| `cannot resolve quay.io/konveyor/oadp-vmfr-access:latest to a digest` or `returned no valid digest` | The default recovery image lookup failed (124: `BSOD_DET__RECOVERY__RESOLVE_TIMEOUT` expired; 127: `skopeo` is missing). Check `skopeo inspect docker://quay.io/konveyor/oadp-vmfr-access:latest`, or set a digest-pinned `BSOD_DET__RECOVERY__IMAGE`. Nothing was created. |
| `must be Kubernetes DNS labels` or `must be pvc, network or csi` | Fix the snapshot class, memory-dump PVC, evidence volume kind or storage ID override. |
| `evidence mount must be an existing non-symlink directory` | Create the evidence directory (it need not be a mount point), or point `BSOD_DET__EVIDENCE__DIR` at its real path. A symlink or other file at the default `${HOME}/bsod-evidence` is refused, not replaced. |
| `preflight failed with status N` | The preceding `preflight-rhov: ERROR:` line names the refused check (for example `guest crash settings do not match the golden image` or `required guest dump paths are missing`). 124 means `BSOD_DET__PREFLIGHT__TIMEOUT` expired. |
| `guest crash-setting validation failed (passive run: the guest execution policy applies, nothing is bypassed; a refusal shows above)` | Preflight runs the read-only validator under the guest's configured PowerShell execution policy, which preflight does not bypass. If the line before is PowerShell refusing to run the script, the policy blocked it: nothing was retried and no metadata was written, and the golden image's policy must let the uploaded validator run. Otherwise the preceding output names the failure. |
| `preflight metadata does not name the launcher Pod and domain` | Preflight wrote incomplete `recovery-metadata.json`; inspect it and start a new run. |
| `watcher exited (status N) before publishing readiness` or `watcher readiness timed out` | Inspect the runner output and, if present, `watcher.log` and `stage-errors.jsonl`. |
| `watcher/recovery pipeline failed with status N` | Inspect `stage-errors.jsonl`, `evidence-summary.json` and `watcher.log`. `armed observation phase exceeded` means no crash happened before the deadline. |
| `current-run evidence summary is absent or reports failure` | `evidence-summary.json` is missing, reports `ok: false` or belongs to another run. |
| `VM <ns>/<vm> is '<status>' after extraction, expected Stopped` or `cannot read the status of VM` | Check the VM with `oc get vm`; the runner does not change it. |

## Tests

[`test/test-bsod-runner.bats`](../../../test/test-bsod-runner.bats) covers argument validation, the refusal of
unsupported arguments and settings before any call, the absence of prompts (on a terminal and with piped input),
timeout validation, recovery image resolution (pinned overrides, one default lookup for an unset or empty value,
failed, slow and malformed answers), the watch run, failure paths, `SIGINT`/`SIGTERM` handling, and contract runs
against the real `preflight-rhov.sh` and `bsod-watcher.sh`, which reach the guest through the real
`bridge--host-guest.py`. Every cluster, guest, `virtctl` and `skopeo` command is a local mock in a cleared environment;
no cluster, VM or registry is contacted. The default driver `test/run-tests.sh` runs it with the other suites; to run it alone from the repository
root:

```bash
bats apps/bsod-detector/test/test-bsod-runner.bats
```

It needs `bats` (bats-core), `jq`, `python3` 3.9 or later, `timeout`, `setsid`, `realpath`, `findmnt`, `sha256sum` and
`sync`. The suite waits for its timeout cases and takes about a minute.

## Related

- [`../host/README.md`](../host/README.md): preflight, watcher, bridge and extraction details.
- [`../../../test/bsod_fixture/README.md`](../../../test/bsod_fixture/README.md): `fxtBSODdet`, the opt-in pytest
  fixture that runs this script in watch mode for one authorized target VM, and the
  [watch-fixture sequence](../../../test/bsod_fixture/README.md#sequence).
- [`../guest/README.md`](../guest/README.md): guest configuration scripts.
- [`../../../README.md`](../../../README.md): evidence format and analysis.
