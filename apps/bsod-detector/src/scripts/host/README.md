# Host Scripts

Scripts that run on the orchestration host (CI operator machine or laptop).

Current extraction contract: `extract--guest-os--crash-info.sh --metadata METADATA.json` reads the shared output directory from metadata and streams `guest-fs--crash-info--<partition>.tgz`, recursively mapping raw pagefile.sys bytes to MEMORY.DMP and retaining EVTX source paths. It does not convert or validate dump bytes, retain loose EVTX or generate JSON/checksums. Its final reliability summary call remains commented out, and EXIT cleanup runs once. A successful exit does not establish archive completeness; the watcher summary validator remains separate.

These scripts manage the full BSOD detection and artifact extraction pipeline orchestrated from outside the Kubernetes cluster.

---

## Files Overview

| File | Purpose |
|------|---------|
| `preflight-rhov.sh` | Fail-closed pre-run validation; generates recovery metadata |
| `bsod-watcher.sh` | Crash watcher run by `../bsod-pipeline/bsod-runner.sh`; reaches the guest only through `bridge--host-guest.py` |
| `extract--guest-os--crash-info.sh` | Offline NTFS artifact extraction from stopped guest disk |
| `bridge--host-guest.py` | QEMU Guest Agent bridge (`ping`, `exec`, `put`, `psfile`) on an explicit, validated target; the only guest path of the watcher and preflight |
| `reliability.py` | Artifact validation, decision logic, summary generation |
| `collect-host-signals.sh` | Parse host-side KVM/Hyper-V crash correlation signals |

---

## Script Overview

### Pipeline entry point: `../bsod-pipeline/bsod-runner.sh`

The entry point for one passive evidence run against a disposable test VM. Its
options, environment variables, effects and troubleshooting are in [`../bsod-pipeline/README.md`](../bsod-pipeline/README.md).
It runs `preflight-rhov.sh`, then `bsod-watcher.sh` with the preflight metadata and a readiness file, and sends no guest
command itself.

---

### `bsod-watcher.sh`

**Purpose**: Passive crash watcher started by `bsod-runner.sh` with `--metadata` and `--ready-file`; without `--metadata` it
runs `preflight-rhov.sh` itself. Run `bsod-watcher.sh --help` for the options.

- Reaches the guest only through `bridge--host-guest.py` next to it, and stops at startup when that file is missing.
- Arms with one bridge ping and a KubeVirt `Panicked` event watch, then writes the run ID to `--ready-file`.
- Pings every `--interval` seconds; after `--miss` missed pings, `reliability.py decision` decides from domstate, VMI phase,
  launcher-pod presence and the event watch whether to capture.
- Captures `domain-bsod.xml`, a screenshot, the KubeVirt memory dump (downloaded with `--port-forward` through a
  VirtualMachineExport it creates and then deletes by name and UID) and host signals, monitors dump write progress, stops the
  VM and runs `extract--guest-os--crash-info.sh --metadata`. It never restarts the VM.
- The extraction is bounded by `BSOD_DET__TIMEOUT__RECOVERY` (default 3600 s). A failed or timed-out extraction, or one
  that returns success without exactly one new `guest-fs--crash-info--<partition>.tgz` that passes the read-only archive
  check (`reliability.py validate-artifact --type archive`), is recorded as a `recovery` stage error, so the summary and
  the run fail; any archive is left in place.
- `BSOD_DET__TIMEOUT__ARMED` (or the legacy `BSOD_DET__ARMED__TIMEOUT`) must be set; `bsod-runner.sh` sets it.
- Output in the run directory: `watcher.log`, `stage-errors.jsonl`, `domain-bsod.xml`, `bsod-screenshot.png`,
  `vm-memory.elf.tar.gz`, `launcher-compute.log`, `host-signals.json`, the extractor's archive and
  `evidence-summary.json`, plus the run ID in the `--ready-file`.

---

### `bridge--host-guest.py`

**Purpose**: QEMU Guest Agent bridge with `ping`, `exec`, `put` and `psfile` and no crash launcher. Run
`bridge--host-guest.py --help` for the target settings and exit statuses.

- The target comes from `BSOD_DET__NS` (or `BSOD_DET__NAMESPACE`), `BSOD_DET__VM__NAME` and `BSOD_DET__POD__NAME`, validated
  before any `oc` call; the domain is always `<ns>_<vm>` and nothing is discovered.
- `psfile` adds no `-ExecutionPolicy` override, so the guest's configured policy applies.
- `preflight-rhov.sh` runs it for every guest call: the agent ping, the read-only crash-settings validation and the two
  fixed read-only checks. `bsod-watcher.sh` runs it for its arming and watch pings.

---

### `preflight-rhov.sh`

**Purpose**: Fail-closed check of a passive run before a watcher is armed. Every failed check stops the script with
`preflight-rhov: ERROR: [<phase>] <message>`, which appears in the xtrace output on stderr, and a nonzero exit. On success
it writes the recovery metadata that `bsod-watcher.sh` and `extract--guest-os--crash-info.sh` read.

**Usage**:

```
preflight-rhov.sh --ns NS --vm VM --out RUN_DIR --metadata FILE --run-id ID \
    --evidence-mount MOUNT --evidence-volume-kind pvc|network|csi --evidence-storage-id ID \
    --snap-class CLASS --recovery-image IMAGE@sha256:DIGEST --memory-dump-pvc PVC [--disk-target vda]
```

Unknown options and a non-empty `BSOD_DET__GUEST_AGENT__BIN` (not supported) are refused in the `args` phase, before any
tool, cluster or guest call.

Callers: `../bsod-pipeline/bsod-runner.sh`, and `bsod-watcher.sh` when started without `--metadata`. Each creates `RUN_DIR`
inside the evidence directory before it calls preflight.

**Prerequisites**:
- Local tools: `oc`, `virtctl` (with `memory-dump get` and `memory-dump download`), `jq`, `python3`, `sha256sum`, `findmnt`,
  `timeout`, `realpath`, `sync`.
- Host helpers in this directory: readable `reliability.py` (run by preflight and `bsod-watcher.sh`) and executable
  `extract--guest-os--crash-info.sh` and `collect-host-signals.sh` (run by `bsod-watcher.sh` after a crash), required even
  when the watcher's `BSOD_DET__HOST_SIGNALS__BIN` replaces one of them, plus a readable `bridge--host-guest.py` (found by
  name, Python 3.9 or later), through which preflight makes every guest call.
- Guest inputs: `validate-crash-settings.ps1` and `src/data/crash-control.json`.
- Cluster: a running VMI whose VM has `runStrategy: Manual`, one running `virt-launcher` Pod, a Block-mode guest PVC, a snapshot
  class whose driver matches the guest PVC provisioner, the VolumeSnapshot API, and the RBAC permissions listed in the script.
- Recovery image: the probe Pod sets `runAsNonRoot` without a user ID, so the image must run as a non-root user, or the namespace
  must assign one (as the OpenShift `restricted-v2` SCC does). Otherwise the container does not start and the probe times out
  after 120 s.
- Guest: a golden image with a responding QEMU guest agent (`configure--OS.ps1 -task 0x02` installs and verifies it) and crash
  settings that already match `crash-control.json`.

**Guest validator**: preflight runs the read-only `src/scripts/guest/validate-crash-settings.ps1`, which replaced
`configure-dumps.ps1`. It compares the live crash settings with `crash-control.json` and changes nothing; it has no option
to download, stage or run any program. There is no fallback to `configure-dumps.ps1`, which changed guest settings.
`BSOD_DET__CONFIGURE__DUMPS` is only a deprecated alias for the validator path, and a file with any other name is refused.

**Input discovery**: input files are found by name, so preflight does not hardcode which directory each one is in.
`validate-crash-settings.ps1`, `crash-control.json`, `reliability.py` and `bridge--host-guest.py` are looked up in
`src/scripts/guest`, `src/scripts/host`, `src/scripts/bsod-pipeline` (skipped when absent) and `src/data`. Exactly one regular
file must match; a missing file or a name found in more than one directory is fatal.

**Phases (in order)**:

| Phase | Checks | Side effects |
|---|---|---|
| `args`, `tools`, `config` | Known flags (unknown ones and a non-empty `BSOD_DET__GUEST_AGENT__BIN` are refused); required tools; required values; run ID format; DNS-label names; evidence kind and storage ID; recovery image digest pin; `BSOD_DET__EVIDENCE__MIN_FREE_GIB` format; validator override name | None |
| `local-inputs` | Watcher helpers in this directory (see Prerequisites); input discovery (above); `virtctl memory-dump` support | None |
| `evidence-storage` | Evidence directory exists and is not a symlink. Without the identity marker (below): the filesystem that contains it (`findmnt -T`) is not `overlay`, `tmpfs`, `ramfs` or `rootfs`, is a network filesystem for kind `network`, and has at least the free-space floor available | None |
| `run-output` | `--out` resolves to a direct child of the evidence directory named after the run ID; checked before it is created. It must then be empty and writable | Creates `RUN_DIR` if missing, sets it to `0700`, writes and removes a durability probe file |
| `vm` | VM `runStrategy: Manual`; VMI `Running`; one running launcher Pod; the libvirt disk maps to exactly one PVC (`reliability.py map-disk`); guest PVC is Block mode with a storage class and size | Temporary local files, removed on exit |
| `storage` | Evidence PVC (unless kind `network` with the identity marker) and memory-dump PVC are Bound and Filesystem mode; memory-dump PVC differs from the guest PVC; snapshot driver matches the provisioner; VolumeSnapshot API present | Creates a missing PVC (ReadWriteOnce, guest storage class; evidence `BSOD_DET__EVIDENCE__STORAGE_SIZE`, memory-dump guest disk size) and waits up to 120 s for it to bind |
| `rbac` | `oc auth can-i` in the VM namespace: first `create` on the `pods/portforward` subresource (see Port-forward permission), then the VM, Pod, event, PVC and VolumeSnapshot permissions listed in the script | None |
| `recovery-image` | A probe Pod checks the recovery image for `bash` and `guestfish`, runs `guestfish --version` and must succeed within 120 s | Temporary Pod (restricted profile: non-root, `RuntimeDefault` seccomp, no privilege escalation, read-only root filesystem, all capabilities dropped, no service-account token), deleted afterwards and on exit |
| `guest` | Every call through `bridge--host-guest.py`: QEMU guest agent answers one of 5 pings; validator JSON is exactly one document with `script`, `action: validated`, `ok`, `matchesRecommended`, `pageFile.adequate` true and `current.AutoReboot` 0; `C:\Windows` present; `MEMORY.DMP` inventory | Uploads the validator and `crash-control.json` to `C:\Windows\Temp` |
| `metadata` | All metadata fields present | Writes `--metadata` (mode `0600`, through a temporary file) |

Preflight does not change the VM lifecycle, guest registry, page file or guest agent, and does not reboot the guest.

**Plain evidence directory**: the evidence directory no longer has to be a mount point. For kinds `pvc` and `csi` the kind is
recorded as declared; only kind `network` is checked against the filesystem type. Unless the identity marker is present with
kind `network`, a PVC named after `--evidence-storage-id` must still be Bound in the VM namespace, and preflight creates it when
it is missing. That PVC is not what backs the local evidence directory.

**Identity marker (test mode)**: when `<evidence directory>/.bsod-storage-identity` is a regular file whose content equals
`--evidence-storage-id`, the `findmnt`, filesystem type and free-space checks are skipped and the metadata records a fixed test
filesystem.

**Port-forward permission**: `bsod-watcher.sh` downloads the memory dump with `virtctl vmexport download --port-forward -n
<namespace>`, which opens a port-forward to the export server Pod: a request to that Pod's `portforward` subresource in the VM
namespace. Preflight checks it with `oc auth can-i create pods --subresource=portforward -n <namespace>`; written as
`pods/portforward`, `auth can-i` would check a Pod named `portforward` instead. A denial stops preflight in the `rbac` phase,
before the probe Pod and any guest call, with an error naming the subresource and the namespace. The check is a self access
review only. It does not open a port-forward, create an export or grant anything, and it does not check the other access the
download uses (reading the VirtualMachineExport, its Service and its token Secret, listing Pods), that the export server Pod is
reachable, or the `get` verb that WebSocket port-forward requests are authorized with on clusters without the
`AuthorizePodWebsocketUpgradeCreatePermission` feature gate (on by default from Kubernetes 1.35).

**Recovery image**: `--recovery-image` (or `BSOD_DET__RECOVERY__IMAGE`) must be digest-pinned: it must end in
`@sha256:<64 hex digits>`, optionally after a tag (`IMAGE:TAG@sha256:DIGEST`, the form that `bsod-runner.sh`
passes after it resolves its default image to the current digest at run time). Any other reference, such as a tag
alone, is refused in the `config` phase, before any cluster call or file change. It is used only for the probe Pod and
recorded unchanged in the metadata. Offline extraction selects its own image (`BSOD_DET__GUEST_FS__CTR_IMG`).

**Environment variables**:

| Variable | Default | Purpose |
|---|---|---|
| `BSOD_DET__EVIDENCE__MOUNT`, `BSOD_EVIDENCE_VOLUME_KIND`, `BSOD_DET__EVIDENCE__STORAGE_ID` | — | Defaults for `--evidence-mount`, `--evidence-volume-kind`, `--evidence-storage-id` |
| `BSOD_DET__SNAPSHOT__CLASS`, `BSOD_DET__RECOVERY__IMAGE`, `BSOD_DET__MEMORY__DUMP_PVC` | — | Defaults for `--snap-class`, `--recovery-image`, `--memory-dump-pvc` |
| `BSOD_DET__EVIDENCE__MIN_FREE_GIB` | `20` | Free-space floor in GiB, a whole number from 0 to 999999 (0 disables the floor) |
| `BSOD_DET__EVIDENCE__STORAGE_SIZE` | `200Gi` | Size of an evidence PVC that preflight creates |
| `BSOD_DET__VALIDATE__CRASH_SETTINGS` | found by name | Guest validator path; the file must be named `validate-crash-settings.ps1` |
| `BSOD_DET__CONFIGURE__DUMPS` | — | Deprecated alias for `BSOD_DET__VALIDATE__CRASH_SETTINGS` (same name rule) |
| `BSOD_DET__CRASH_CONTROL__FILE` | found by name | `crash-control.json` path |
| `BSOD_DET__GUEST_AGENT__BIN` | — | Not supported: a non-empty value is refused in the `args` phase |

For `bridge--host-guest.py`, preflight exports `BSOD_DET__NAMESPACE`, `BSOD_DET__VM__NAME`, `BSOD_DET__POD__NAME` and
`BSOD_DET__DOMAIN__NAME`. Every guest call goes through the bridge: the agent ping, the read-only crash-settings
validation and the two fixed checks (guest paths, pre-crash dump inventory). The bridge's `psfile` adds no
execution-policy override, so a guest policy that blocks the validator stops the run with PowerShell's refusal followed
by `guest crash-setting validation failed (passive run: the guest execution policy applies, nothing is bypassed; a refusal shows above)`,
and it is not retried. That suffix is added to every failed validation, so the cause is the preceding output.

**Output**: the `--metadata` file (schema 2): `runId`, `outputDir`, `namespace`, `vm`, `launcherPod`, `domain`, `node`,
`guestPvc`, `diskName`, `diskTarget`, `memoryDumpPvc`, `snapshotClass`, `storageClass`, `storageProvisioner`, `storageSize`,
`volumeMode`, `recoveryImage`, `recoveryImageContract` (`bash+guestfish-v1`), `armedEpoch`, `preCrashInventory` (`MEMORY.DMP`
only) and `evidenceMount` (`target`, `source`, `fsType`, `device`, `kind`, `id`). `evidenceMount.target` is the mount point that
contains the evidence directory, which can be a parent of it.

**Isolated tests**: the preflight cases in `test/test-rhov-reliability.bats` use stubbed `oc`, `virtctl` and `findmnt`
commands and an inert validator placeholder; the real `bridge--host-guest.py` carries every guest call to the stubbed `oc`,
which answers only the agent ping, file uploads and the three fixed read-only guest commands. They do not contact a
cluster or a guest. Most cases run the in-tree
script, so they also find the checkout's real helpers and `crash-control.json` by name. The discovery and helper cases use a
temporary app tree of placeholder files. Run them from `apps/bsod-detector` with:

```
bats --filter preflight test/test-rhov-reliability.bats
```

---

### `extract--guest-os--crash-info.sh`

**Purpose**: Offline NTFS artifact extraction from stopped VM disk.

**Usage**: `extract--guest-os--crash-info.sh --metadata METADATA.json`.
Optionally export `BSOD_DET__GUEST_FS__CTR_IMG` before running the extractor or watcher. The extractor
passes the value directly to `virtctl guestfs --image`; unset or empty uses the pinned default
`quay.io/kubevirt/libguestfs-tools:20261112_5c3989e66e`.
The legacy image environment variable is not consulted.
Run it as an executable, as the watcher does; it is not a sourceable shell library.
The output directory comes only from metadata `.outputDir`; there is no extractor `--out` option (watcher and preflight keep theirs).
The extractor preserves the provided path spelling and accepts existing directory aliases and arbitrary directory names.
Metadata `.runId` is read independently of the output directory name. Existing extraction artifacts do not trigger a stale-output rejection.
The extractor needs only `runId`, `outputDir`, `namespace`, `vm` and `guestPvc` metadata fields.
JSON/parser/checksum generation is removed. Existing outputs are not parsed, validated or rewritten; the parser placeholder comment does not perform conversion.
It does not revalidate evidence-mount identity or preflight-only storage/image fields.
Preflight's persistent-storage validation is unchanged; extraction no longer checks whether that mount changed afterwards.
Extraction inherits stdout/stderr (captured in `watcher.log` when called by the watcher); it creates no `extraction.log` or stage-error entries. The final summary invocation is commented out pending the Python refactor; pre-existing summary and stage-error files are not revalidated or modified.
`trap 'Cleanup "$?" "${guestfsPid}" "${guestfsStdIn}" "${hlprPod}"' EXIT` is the only cleanup; no custom INT/TERM trap
is added. The virtctl PID and stdin descriptor start as 0, so failures before virtctl starts make no kill, wait or
delete calls. Cleanup deletes `hlprPod` with one blocking `oc delete --ignore-not-found --timeout=60s --wait=true` only
if this run's virtctl was still running when cleanup began; liveness is not proof that the same-name Pod is this run's
helper, and an exited virtctl has already requested deletion of any Pod it created. Cleanup always closes the owned
stdin descriptor and reaps virtctl. After a clean exit it reaps before deleting (virtctl attaches to the Running Pod
and exits on EOF); after a failure it deletes first, which also ends a virtctl wait on a Pending Pod. The exit status
is the delete failure, else the virtctl failure, else the original status. A terminating signal keeps its status
because Bash re-raises it after the trap. The trap sees the status of the last completed command (usually 0); when it
is 0, cleanup takes the clean-exit order and the reap lasts until virtctl exits (on EOF once attached, or after
upstream's 500s Pending limit).

**Responsibilities**:
- Validate output path and preflight metadata integrity
- Require the metadata target VM's printable status to be **Stopped**, using a direct process substitution; no VMI absence or namespace-wide PVC scan is performed. Empty/malformed responses and non-Stopped statuses block extraction, but valid Stopped JSON followed by an API failure can pass because the producer exit status is not propagated. This point-in-time status check is not an exclusive PVC lock.
- Reject a pre-existing `libguestfs-tools-<pvc>` Pod with one `oc get` before starting virtctl; it is never adopted or
  deleted.
- Run `virtctl -n <ns> guestfs --vm <vm> --image <image> <pvc>` as a Bash coprocess. Its PID is saved at once, its
  stdin write end moves to a descriptor owned by the extractor and its stdout goes to stderr. Upstream virtctl
  creates `libguestfs-tools-<pvc>` with container `libguestfs` and the block PVC at `/dev/vda`, waits up to 500s for
  Running, then attaches a TTY. Stdin EOF ends the attach, after which virtctl deletes the Pod without waiting.
- Wait natively on the named Pod: `oc wait --for=create --timeout=60s`, then `--for=condition=Ready --timeout=180s`
  (stdout discarded). `--for=create` needs an oc client built on kubectl 1.31 or later (OpenShift 4.18+). A virtctl
  exit before Pod creation is noticed only after the 60s create timeout, and a later one only when a wait or
  liveness check fails; cleanup then reports virtctl's failure status. virtctl must still run after the Ready wait
  and after extraction.
- Upstream exposes no Pod UID, so a same-name Pod created by someone else between the pre-check and virtctl's create
  cannot be told apart from this run's helper. A same-name Pod that does not use the PVC makes virtctl's own create
  fail, and upstream's deferred delete then removes it; the extractor cannot prevent that.
- Discover filesystems once through `FindNTFS "${hlprPod}" "${helperPodCtr}"`, whose required arguments select the
  pod/container independently of the caller's variables. Its process-substitution status remains unchecked:
  failed/empty discovery can reach placeholder artifacts and return zero without the deferred summary gate; partial
  valid producer output can still trigger extraction despite the producer failure.
- Probe each NTFS partition with readonly `guestfish -ra /dev/vda ... mount-ro ... ls /Windows`; failed probes continue to the next partition. `set-program virt-sh` sets an informative name, not a different executable.
- Iterate `fileArr` original keys, default empty mappings to the source path, normalize file/directory trailing slashes and anchor each final destination under the helper temporary directory. Recursively `copy-out` to the destination parent inside a subshell retaining `exec -a virt-sh`; then rename the source basename with native `mv -T` when necessary. A failed copy stops that helper Bash before rename and the outer loop continues independently. Each copy starts a separate guestfish session; the parent helper Bash survives the subshell exec to rename and reach its final `true`.
- Test `/tmp/bsod--guest-files--<epoch>/` inside the helper, then stream helper `tar zc` to runner `guest-fs--crash-info--<partition>.tgz` and stop scanning partitions. The temporary name has no PID suffix. Directory existence does not prove any file copied: all failed copies can leave an empty archive. Tar failure can leave partial archive bytes on the runner; no transactional cleanup is claimed.
- Archive-only output has no loose EVTX or implicit unpacking. The extractor final validator is commented out, so missing/empty archives can return zero. The separate watcher `natural-rhov` summary does not require loose EVTX files, a checksum manifest or a stage result; it requires the archive, which the watcher and the summary check read-only (a complete gzip tar with `MEMORY.DMP` and both EVTX logs). The extractor no longer generates JSON or checksums.
- Do not invoke the commented final `reliability.py write-summary` call or write a fresh `extraction-summary.json`

**Output structure**:
```
guest-fs--crash-info--<partition>.tgz  (archive members: Windows/System32/winevt/Logs/*.evtx)
```

**Offline analysis**: EVTX files are archive members, not loose `guestFS_*` outputs. Unpack manually into a separate directory before opening them in Windows Event Viewer. Raw pagefile.sys bytes may be archived as MEMORY.DMP; this is not conversion or validation of a Windows dump. DedicatedDump.sys and Minidump/ are not requested; no platform-specific dump availability or verdict is promised here. KubeVirt memory capture is a separate fallible watcher operation.

**Environment Variables**:

| Variable | Purpose |
|---|---|
| `BSOD_DET__GUEST_FS__CTR_IMG` | `virtctl guestfs` image; unset or empty uses the pinned tag, no legacy fallback |

---

### `collect-host-signals.sh`

**Purpose**: Parse host-side KVM/Hyper-V crash-correlation signals from pre-captured files.

**Called by**: `bsod-watcher.sh` → `CaptureHostSignals()` with `--vm <domain> --log-file launcher-compute.log --domain-xml domain-bsod.xml`

**Responsibilities**:
- Scan `launcher-compute.log` for Intel split-lock `#AC` trap patterns defined in `host-signals.json`
- Extract Hyper-V enlightenment feature states from `domain.xml` (tlbflush, ipi, vapic, spinlocks, synictimer)
- Detect if split-lock mitigation is applied (tlbflush + ipi both off)
- Generate crash-correlation assessment

**Operates fully offline** — reads pre-captured files, never connects to the node or pod directly (important for OpenShift/KubeVirt where kernel log and domain live in different pods).

**Output** (`host-signals.json`):
```json
{
  "ok": true,
  "vm": "windows-bsod_win2022-vm-hjoshi1",
  "kernelSignals": [{"id": "split-lock-trap", "count": 0, "relatedBugCheck": "0x00020001", "matches": []}],
  "splitLockDetected": false,
  "hyperv": {"features": [{"name": "tlbflush", "state": "absent", "risk": "high", "present": false}, ...], "mitigationApplied": false},
  "assessment": ["No split-lock #AC traps found in the examined kernel-log window."]
}
```

**Data source**: `src/data/host-signals.json` — defines signal patterns and Hyper-V feature list.

---

### `reliability.py`

**Purpose**: Artifact validation, evidence integrity, and summary generation.

**Commands**:
- `decision` — crash capture decision from QGA misses + domstate + pvpanic
- `progress-step` — advance dump write progress state machine
- `validate-artifact` — check individual file format (screenshot/memory/dump/evtx/json/log/archive)
- `write-summary` — generate extraction-summary.json or evidence-summary.json
- `map-disk` — map libvirt disk target to VMI PVC

**Required artifact types per mode**:

| Mode | Required types |
|---|---|
| `natural-rhov` | screenshot, memory, log, json, archive |
| `rhov-snapshot-recovery` | memory, json |

No stage result file (such as the obsolete `events.json` or `parse-dump-header.json`) is required or interpreted; a
checksum manifest is verified only when present. Any other mode is recorded as an `unknown summary mode` stage error and
fails the summary.

**Note**: `dump` is not a required type in these modes. The current extractor does not extract dumps; this policy is not a platform-availability guarantee.

**Manifest validation rules**:
- Log files (`.log`, `.xml`) — exempt from manifest (still being written at manifest time)
- `checksums.sha256` — exempt from manifest (cannot be in its own manifest)
- Summary files (`extraction-summary.json`, `evidence-summary.json`) — excluded from scan (generated after manifest)
- All other classified artifacts — must have manifest entry and matching hash

---

## Execution Flow (Passive Watch)

The [watch-fixture sequence](../../../test/bsod_fixture/README.md#sequence) shows the same run as a sequence,
including a failed preflight and the armed deadline.

```
../bsod-pipeline/bsod-runner.sh [--mode watch]
  ├─ preflight-rhov.sh
  │    ├─ Evidence directory, run output, VM, storage, RBAC and recovery-image probe checks
  │    ├─ QGA ping (5 retries) via bridge--host-guest.py
  │    ├─ validate-crash-settings.ps1 (read-only, via bridge--host-guest.py) → settings and page file match crash-control.json
  │    ├─ Read-only guest path check and MEMORY.DMP inventory via bridge--host-guest.py
  │    └─ write recovery-metadata.json
  │
  ├─ bsod-watcher.sh (background)
  │    ├─ Ping via bridge--host-guest.py every 5s
  │    ├─ Capture decision after QGA miss threshold plus domain/VMI/pod evidence, or current KubeVirt Panicked event
  │    ├─ CaptureScreenshot, CaptureMemory (→ vm-memory.elf.tar.gz)
  │    ├─ CaptureHostSignals
  │    ├─ WaitForDumpMonitor (non-fatal on failure)
  │    ├─ StopVMAndRecover: stop the VM; within 120s confirm Stopped, launcher Pod gone, guest PVC Bound
  │    ├─ extract--guest-os--crash-info.sh
  │    │    ├─ Require target VM printableStatus Stopped
  │    │    ├─ Create guestfs-ntfs pod
  │    │    ├─ Detect Windows partition dynamically
  │    │    ├─ Independent readonly guestfish copy-out per file
  │    │    ├─ Stream mapped guest-fs--crash-info--<partition>.tgz
  │    │    └─ EXIT cleanup once (no final summary invocation)
  │    └─ write evidence-summary.json (the VM stays Stopped)
  │
  ├─ Wait for watcher readiness; nothing is injected
  └─ Require watcher exit 0, an ok evidence-summary.json for this run and a Stopped VM
```

## Environment Variable Convention

All variables follow Red Hat Chaos Team naming: `BSOD_DET__[<COMPONENT>__]<NAME>`

- Prefix: `BSOD_DET`
- Component separator: `__` (double underscore)
- Multi-word within component: `_` (single underscore)

---

## Function Reference

### preflight-rhov.sh

**Purpose**: Fail-closed pre-run validation (see the `preflight-rhov.sh` section above for phases, inputs and outputs).

#### Helper Functions

| Function | Purpose |
|----------|---------|
| `Die()` | Record `preflight-rhov: ERROR: [<phase>] <message>` in the xtrace output and fail (the script exits through `errexit`) |
| `FindFile()` | Print the one path of a file name under `src/scripts/{guest,host,bsod-pipeline}` or `src/data`; fail on no match or on an ambiguous match |
| `ValidName()` | Validate Kubernetes DNS label format (lowercase alphanumerics and hyphens) |
| `RunTimed()` | Run a tool that has no timeout flag; TERM after N seconds, KILL 5 seconds later |
| `Cleanup()` | EXIT trap: delete the probe Pod if it was created and remove the temporary directory |
| `AwaitPhase()` | Poll a resource's `.status.phase` for up to 120 s; report Done, Failed or TimedOut |
| `EnsurePVC()` | Create a PVC only when it is reported missing, wait for it to bind, then require Bound and Filesystem mode |

INT and TERM exit with status 130 and 143; the EXIT trap still runs.

#### Output

- `--metadata` file (schema 2) with the VM, launcher Pod, disk/PVC mapping, storage, recovery image, pre-crash inventory
  and evidence filesystem fields.

---

### extract--guest-os--crash-info.sh

**Purpose**: Offline NTFS artifact extraction from stopped VM disk via guestfs-ntfs pod.

#### Helper Functions

| Function | Purpose |
|----------|---------|
| `FindNTFS()` | Read filesystem discovery from the required helper pod/container |
| `Cleanup()` | EXIT-only: close virtctl stdin, reap it, delete `hlprPod` if virtctl ran when cleanup began |

#### Extraction Flow

1. Read the five required metadata fields and create the shared output directory.
2. Require target VM printableStatus Stopped; process-substitution producer status is not propagated.
3. Reject a pre-existing helper, start the `virtctl guestfs` coprocess, then wait for its Pod to exist and be Ready.
4. Probe each NTFS partition, independently copy requested EVTX files in the helper, then stream `guest-fs--crash-info--<partition>.tgz`.
5. Leave only `# Python Code to parse MEMORY.DMP` as a placeholder; no parser, JSON or checksum generation is performed.
6. Skip the commented final summary validator; run EXIT cleanup once. Native errors remain visible, but zero is not extraction-completeness proof.

Output, when its stage succeeds: `guest-fs--crash-info--<partition>.tgz`. It may include raw pagefile.sys bytes named MEMORY.DMP; this rename is not conversion or validation as a Windows dump. No JSON/parser/checksum files, fresh extraction summary, loose EVTX or extraction log are produced. Existing watcher outputs are left unchanged.

---

### reliability.py

**Purpose**: Artifact validation, evidence integrity, and summary generation.

#### Key Functions

| Function | Purpose |
|----------|---------|
| `Emit()` | Print JSON to stdout and exit with code |
| `CrashDecision()` | Decide "capture" vs "observe" vs "fail" from QGA misses + domstate + pvpanic |
| `ParseDomstats()` | Extract disk write bytes for target device from virsh domstats output |
| `Domstats()` | Parse domstats from stdin; emit write bytes |
| `InitialProgressState()` | Create empty progress state machine for a disk device |
| `AdvanceProgress()` | State machine: track write progress, detect quiescence, complete on idle |
| `ProgressStep()` | Load state, parse domstats from stdin, advance, save state, emit result |
| `ValidatePng()` | Verify PNG signature, chunk CRCs, IHDR, IEND structure |
| `ElfCoreLayout()`, `ValidateElf()` | Validate an ELF `ET_CORE` header and program header table extents (KubeVirt writes `e_ehsize` 0) |
| `ValidateMemoryTargz()` | Validate the KubeVirt `vm-memory.elf.tar.gz` (one ELF member); any unexpected error is reported as corrupt |
| `ValidateDump()` | Validate a PAGEDU64 (Windows kernel dump) header |
| `ValidateEvtx()` | Check EVTX magic header (ElfFile\x00) |
| `ArtifactType()` | Classify and validate file format (screenshot/memory/dump/evtx/json) |
| `Sha256File()` | Compute SHA256 hash of a file |
| `ValidateArtifact()` | Validate single artifact file; emit format + hash |
| `Classify()` | Classify file by name (screenshot, memory, evtx, json, log, checksums) |
| `WriteSummary()` | Load/validate manifest, scan artifacts, check required types, emit evidence-summary.json |
| `MapDisk()` | Map libvirt disk target to VMI PVC by parsing domain XML + VMI spec |

#### Artifact Validation Modes

| Mode | Required artifact types |
|------|------------------------|
| `natural-rhov` | screenshot, memory, log, json, archive |
| `rhov-snapshot-recovery` | memory, json |

Neither mode requires a loose EVTX file, a checksum manifest or a stage result; any other mode fails the summary as
unknown. Screenshots must be PNG; dumps must be PAGEDU64 with at least a complete 0x2000-byte header.

#### Commands

- `decision`: Crash capture decision from evidence
- `progress-step`: Advance dump write progress state machine
- `validate-artifact`: Validate individual file format
- `write-summary`: Generate evidence-summary.json
- `map-disk`: Map libvirt disk to VMI PVC

---

### collect-host-signals.sh

**Purpose**: Parse host-side KVM/Hyper-V crash-correlation signals from pre-captured files.

#### Helper Functions

| Function | Purpose |
|----------|---------|
| `warn()` | Print diagnostic message to stderr |
| `die()` | Print fatal error and exit with code 2 |
| `have()` | Return 0 if command exists on PATH |

#### Signal Analysis

1. **Kernel log retrieval** (lines 88–111):
   - Priority: `--log-file` (file) > `--dmesg` flag > `journalctl -k` (live)
2. **Scan kernel log** (lines 113–156):
   - Extract patterns defined in host-signals.json
   - Parse KVM thread, trap address, address space
   - Flag split-lock #AC traps
3. **Extract Hyper-V enlightenments** (lines 158–203):
   - Parse domain XML for feature elements (tlbflush, ipi, vapic, etc.)
   - Detect if mitigation applied (tlbflush + ipi both off)
4. **Generate assessment** (lines 206–227):
   - Correlate split-lock traps with Hyper-V config
   - Identify HYPERVISOR_ERROR (0x20001) signature

#### Output

```json
{
  "ok": true,
  "vm": "...",
  "collectedAt": "...",
  "kernelSignals": [...],
  "splitLockDetected": true|false,
  "hyperv": { "features": [...], "mitigationApplied": true|false },
  "assessment": ["..."],
  "warnings": ["..."]
}
```
