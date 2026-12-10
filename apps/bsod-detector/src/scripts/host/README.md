# Host Scripts

Scripts that run on the orchestration host (CI operator machine or laptop).

Current extraction contract: `extract--guest-os--crash-info.sh --metadata METADATA.json` reads the shared output directory from metadata and streams `guest-fs--crash-info--<partition>.tgz`, recursively mapping raw pagefile.sys bytes to MEMORY.DMP and retaining EVTX source paths. It does not convert or validate dump bytes, retain loose EVTX or generate JSON/checksums. Its final reliability summary call remains commented out, and EXIT cleanup runs once. A successful exit does not establish archive completeness; the watcher summary validator remains separate.

These scripts manage the full BSOD detection and artifact extraction pipeline orchestrated from outside the Kubernetes cluster.

---

## Files Overview

| File | Purpose |
|------|---------|
| `preflight-rhov.sh` | Fail-closed pre-run validation; generates recovery metadata |
| `watch-crash.sh` | Background BSOD detection & memory capture orchestration |
| `extract--guest-os--crash-info.sh` | Offline NTFS artifact extraction from stopped guest disk |
| `guest-agent.py` | Python CLI for QEMU Guest Agent communication (PowerShell tunnel) |
| `reliability.py` | Artifact validation, decision logic, summary generation |
| `collect-host-signals.sh` | Parse host-side KVM/Hyper-V crash correlation signals |
| `parse-dump-header.sh` | Extract Windows bugcheck code from crash dump headers |

---

## Script Overview

### `trigger-bsod-intentional.sh`

**Purpose**: Main orchestration entry point for intentional BSOD testing. Enforces explicit authorization before any destructive action.

**All steps performed (in order)**:

**Authorization guards (before any action)**
- Crash type argument `$1` must be supplied — no silent default (destructive operation)
- Crash type must be one of `0x01..0x09` (NotMyFault supported codes)
- `BSOD_DET__VM__NAME` and `BSOD_DET__NAMESPACE` must be explicitly set
- `BSOD_DET__CONFIRM_TARGET` must equal `BSOD_DET__VM__NAME` — prevents accidental wrong-VM runs
- Evidence root must be non-empty
- Timeouts must be positive integers

**Initialization**
- Generates unique `runId` = `YYYYMMDDTHHMMSSz-intentional-PID-RANDOM`
- Creates `outDir` = `evidenceRoot/runId` (fails if already exists)
- Creates run-scoped temp dir for guestfish cache (`/tmp/bsod-injector-<runId>.XXXXXX`)
- Exports `LIBGUESTFS_CACHEDIR` and `LIBGUESTFS_TMPDIR` to run-scoped dir
- Registers `Cleanup()` on EXIT (kills watcher, removes scoped temp dir)
- Registers `OnSignal` on INT/TERM (exits with correct signal code)

**Phase 1 — Preflight** (`preflight-rhov.sh`)
- Runs `preflight-rhov.sh --require-trigger` (see the `preflight-rhov.sh` section). Preflight no longer accepts that flag
  and refuses it as an unknown argument in its `args` phase, so this script now stops there (PR #64 removes it)
- Exports `BSOD_DET__POD__NAME` and `BSOD_DET__DOMAIN__NAME` from metadata

**Phase 2 — Guest cleanup**
- Removes `C:\Windows\MEMORY.DMP` and `C:\Windows\Minidump\*.dmp` via guest-agent
- Verifies cleanup: `memory=false` and `minidumpCount=0` — Die if stale dumps remain

**Phase 3 — Start watcher** (`watch-crash.sh`, background)
- Starts watcher in background, records `watcherPid`
- Polls `watcher-ready` file until it contains the run ID (max `readyTimeout` seconds)
- Die if watcher exits before publishing readiness

**Phase 4 — Inject BSOD** (`notmyfaultc64.exe`)
- Calls `guest-agent.py exec-crash notmyfaultc64.exe /accepteula /crash <crashType>`
- Waits up to 90s for QGA to confirm crash delivery (disconnect = success)

**Phase 5 — Wait for completion**
- Waits for watcher background process to exit
- Die if `watcherStatus != 0`
- Validates `evidence-summary.json` has `ok=true` and correct `runId`

**Cleanup (EXIT trap)**
- Kills watcher process if still running
- Removes run-scoped temp dir (never touches shared paths)

**Environment Variables**:

| Variable | Required | Purpose |
|---|---|---|
| `BSOD_DET__VM__NAME` | **Yes** | Target VM — no default |
| `BSOD_DET__NAMESPACE` | **Yes** | Namespace — no default |
| `BSOD_DET__CONFIRM_TARGET` | **Yes** | Must equal VM name to authorize crash |
| `BSOD_DET__EVIDENCE__DIR` | No | Evidence root (default: `/mnt/persistent-bsod-evidence`) |
| `BSOD_DET__SNAPSHOT__CLASS` | No | Storage snapshot class |
| `BSOD_DET__MEMORY__DUMP_PVC` | No | Memory dump PVC name |
| `BSOD_DET__READY__TIMEOUT` | No | Watcher readiness timeout (default: 300s) |
| `BSOD_DET__PREFLIGHT__TIMEOUT` | No | Preflight timeout (default: 300s) |
| `BSOD_DET__RECOVERY__IMAGE` | No | Digest-pinned guestfs image |

**Example**:
```bash
BSOD_DET__VM__NAME="win2022-vm-hjoshi1" \
BSOD_DET__NAMESPACE="windows-bsod" \
BSOD_DET__CONFIRM_TARGET="win2022-vm-hjoshi1" \
  ../crash-injector/trigger-bsod-intentional.sh 0x01
```

---

### `watch-crash.sh`

**Purpose**: Background BSOD detection, memory capture, and recovery orchestration.

**Responsibilities**:
- Poll VM via QGA ping every 5s; detect BSOD when pings exceed miss threshold
- After the QGA miss threshold, use libvirt `domstate`, VMI phase, launcher-pod presence, and a current KubeVirt `Panicked` event as capture evidence. These signals identify an unresponsive guest but do not independently prove a Windows bug-check.
- Capture full physical memory via `virtctl memory-dump get` → writes ELF dump to PVC
- Download ELF dump via `virtctl vmexport download --format gzip` (no port-forward, no token in logs)
- Clean up stale VirtualMachineExports on same PVC before creating new one
- Capture VNC screenshot, domain XML, host signals
- Monitor dump write progress (virsh domstats)
- Stop VM using `virtctl stop`
- Call `extract--guest-os--crash-info.sh` for offline NTFS extraction
- Restart VM after recovery
- Generate `evidence-summary.json`

**Memory dump flow**:
```
virtctl memory-dump get → KubeVirt freezes VM → writes RAM to PVC (ELF ET_CORE, ~1.5GB compressed)
Create VirtualMachineExport on PVC
virtctl vmexport download --format gzip --port-forward --insecure → vm-memory.elf.tar.gz
Delete VirtualMachineExport
virtctl memory-dump remove
```

**Why virtctl vmexport download** (replaced port-forward + curl):
- No token exposed in logs — virtctl resolves auth internally
- virtctl manages its own port-forward — no connection drops on large files
- Simpler — 1 command replaces 30+ lines of retry loop + pfPid management

**Developer tools (commented out — run offline)**:
- `elf2dmp` conversion → `vm-memory-windows.dmp` (17GB — run offline against vm-memory.elf.tar.gz)
- Volatility3 analysis (windows.info, crashinfo, driverscan, dumpfiles)

**Primary artifact**: `vm-memory.elf.tar.gz` (~1.5GB compressed from 16GB RAM) — KubeVirt captures independently of guest pagefile state, but API, storage, export or download failures can prevent capture.

**Output**:
```
bsod-screenshot.png          (VNC screenshot at crash)
vm-memory.elf.tar.gz         (primary memory artifact ~1.5GB compressed)
domain-bsod.xml              (libvirt domain XML captured at crash moment — state=crashed/paused)
domain.xml                   (pre-crash backup captured in Phase 2b)
host-signals.json            (host diagnostics)
launcher-compute.log         (KVM launcher logs)
watcher.log                  (full execution trace)
stage-errors.jsonl           (per-stage error tracking)
evidence-summary.json        (final pipeline verdict)
```

---

### `preflight-rhov.sh`

**Purpose**: Fail-closed check before a watcher is armed. Every failed check stops the script with
`preflight-rhov: ERROR: [<phase>] <message>`, which appears in the xtrace output on stderr, and a nonzero exit. On success
it writes the recovery metadata that `watch-crash.sh` and `extract--guest-os--crash-info.sh` read.

**Usage**:

```
preflight-rhov.sh --ns NS --vm VM --out RUN_DIR --metadata FILE --run-id ID \
    --evidence-mount MOUNT --evidence-volume-kind pvc|network|csi --evidence-storage-id ID \
    --snap-class CLASS --recovery-image IMAGE@sha256:DIGEST --memory-dump-pvc PVC [--disk-target vda]
```

Callers: `watch-crash.sh` (when started without `--metadata`), which creates `RUN_DIR` inside the evidence directory before
it calls preflight. The retired `--require-trigger` flag is refused as an unknown argument in the `args` phase, before any
tool, cluster or guest call; `trigger-bsod-intentional.sh` on this branch's base still passes it and therefore stops there
(PR #64 removes that script).

**Prerequisites**:
- Local tools: `oc`, `virtctl` (with `memory-dump get` and `memory-dump download`), `jq`, `python3`, `sha256sum`, `findmnt`,
  `timeout`, `realpath`, `sync`.
- Host helpers in this directory, the ones `watch-crash.sh` runs: readable `guest-agent.py` and `reliability.py` (preflight also
  runs both), and executable `extract--guest-os--crash-info.sh` and `collect-host-signals.sh` (run after a crash). They are required
  even when `BSOD_DET__GUEST_AGENT__BIN` or the watcher's `BSOD_DET__HOST_SIGNALS__BIN` replaces one of them.
- Guest inputs: `validate-crash-settings.ps1` and `src/data/crash-control.json`.
- Cluster: a running VMI whose VM has `runStrategy: Manual`, one running `virt-launcher` Pod, a Block-mode guest PVC, a snapshot
  class whose driver matches the guest PVC provisioner, the VolumeSnapshot API, and the RBAC permissions listed in the script.
- Recovery image: the probe Pod sets `runAsNonRoot` without a user ID, so the image must run as a non-root user, or the namespace
  must assign one (as the OpenShift `restricted-v2` SCC does). Otherwise the container does not start and the probe times out
  after 120 s.
- Guest: a golden image with a responding QEMU guest agent (`configure--OS.ps1 -task 0x02` installs and verifies it) and crash
  settings that already match `crash-control.json`.

**Companion dependency**: the read-only guest validator `src/scripts/guest/validate-crash-settings.ps1` is added by
[PR #8](https://github.com/redhat-chai-bot/RedHatQE_OpenShift-LP-QE--Tools/pull/8), which also removes `configure-dumps.ps1`.
Until that file is in the checkout, or `BSOD_DET__VALIDATE__CRASH_SETTINGS` names a copy of it, preflight stops in the
`local-inputs` phase, before it contacts the cluster or the guest, with:
`required file not found under guest/host/bsod-pipeline/data: validate-crash-settings.ps1`.
There is no fallback to `configure-dumps.ps1`, which changes guest settings. `BSOD_DET__CONFIGURE__DUMPS` is only a deprecated
alias for the validator path, and a file with any other name is refused.

**Input discovery**: input files are found by name, so preflight does not hardcode which directory each one is in.
`validate-crash-settings.ps1`, `crash-control.json`, `guest-agent.py` and `reliability.py` are looked up in
`src/scripts/guest`, `src/scripts/host`, `src/scripts/bsod-pipeline` (skipped when absent) and `src/data`. Exactly one regular
file must match; a missing file or a name found in more than one directory is fatal.

**Phases (in order)**:

| Phase | Checks | Side effects |
|---|---|---|
| `args`, `tools`, `config` | Known flags; required tools; required values; run ID format; DNS-label names; evidence kind and storage ID; recovery image digest pin; `BSOD_DET__EVIDENCE__MIN_FREE_GIB` format; validator override name | None |
| `local-inputs` | Watcher helpers in this directory (see Prerequisites); input discovery (above); `virtctl memory-dump` support | None |
| `evidence-storage` | Evidence directory exists and is not a symlink. Without the identity marker (below): the filesystem that contains it (`findmnt -T`) is not `overlay`, `tmpfs`, `ramfs` or `rootfs`, is a network filesystem for kind `network`, and has at least the free-space floor available | None |
| `run-output` | `--out` resolves to a direct child of the evidence directory named after the run ID; checked before it is created. It must then be empty and writable | Creates `RUN_DIR` if missing, sets it to `0700`, writes and removes a durability probe file |
| `vm` | VM `runStrategy: Manual`; VMI `Running`; one running launcher Pod; the libvirt disk maps to exactly one PVC (`reliability.py map-disk`); guest PVC is Block mode with a storage class and size | Temporary local files, removed on exit |
| `storage` | Evidence PVC (unless kind `network` with the identity marker) and memory-dump PVC are Bound and Filesystem mode; memory-dump PVC differs from the guest PVC; snapshot driver matches the provisioner; VolumeSnapshot API present | Creates a missing PVC (ReadWriteOnce, guest storage class; evidence `BSOD_DET__EVIDENCE__STORAGE_SIZE`, memory-dump guest disk size) and waits up to 120 s for it to bind |
| `rbac` | `oc auth can-i` in the VM namespace: first `create` on the `pods/portforward` subresource (see Port-forward permission), then the VM, Pod, event, PVC and VolumeSnapshot permissions listed in the script | None |
| `recovery-image` | A probe Pod checks the recovery image for `bash` and `guestfish`, runs `guestfish --version` and must succeed within 120 s | Temporary Pod (restricted profile: non-root, `RuntimeDefault` seccomp, no privilege escalation, read-only root filesystem, all capabilities dropped, no service-account token), deleted afterwards and on exit |
| `guest` | QEMU guest agent answers one of 5 pings; validator JSON is exactly one document with `script`, `action: validated`, `ok`, `matchesRecommended`, `pageFile.adequate` true and `current.AutoReboot` 0; `C:\Windows` present; `MEMORY.DMP` inventory | Uploads the validator and `crash-control.json` to `C:\Windows\Temp`; the validator itself stages nothing |
| `metadata` | All metadata fields present | Writes `--metadata` (mode `0600`, through a temporary file) |

Preflight does not change the VM lifecycle, guest registry, page file or guest agent, and does not reboot the guest.

**Plain evidence directory**: the evidence directory no longer has to be a mount point. For kinds `pvc` and `csi` the kind is
recorded as declared; only kind `network` is checked against the filesystem type. Unless the identity marker is present with
kind `network`, a PVC named after `--evidence-storage-id` must still be Bound in the VM namespace, and preflight creates it when
it is missing. That PVC is not what backs the local evidence directory.

**Identity marker (test mode)**: when `<evidence directory>/.bsod-storage-identity` is a regular file whose content equals
`--evidence-storage-id`, the `findmnt`, filesystem type and free-space checks are skipped and the metadata records a fixed test
filesystem.

**Port-forward permission**: `watch-crash.sh` downloads the memory dump with `virtctl vmexport download --port-forward
-n <namespace>`, which opens a port-forward to the export server Pod: a request to that Pod's `portforward` subresource in the
VM namespace. Preflight checks it with `oc auth can-i create pods --subresource=portforward -n <namespace>`; written as
`pods/portforward`, `auth can-i` would check a Pod named `portforward` instead. A denial stops preflight in the `rbac` phase,
before the probe Pod and any guest call, with an error naming the subresource and the namespace. The check is a self access
review only. It does not open a port-forward, create an export or grant anything, and it does not check the other access the
download uses (reading the VirtualMachineExport, its Service and its token Secret, listing Pods), that the export server Pod is
reachable, or the `get` verb that WebSocket port-forward requests are authorized with on clusters without the
`AuthorizePodWebsocketUpgradeCreatePermission` feature gate (on by default from Kubernetes 1.35).

**Recovery image**: `--recovery-image` (or `BSOD_DET__RECOVERY__IMAGE`) must be digest-pinned: it must end in
`@sha256:<64 hex digits>`, optionally after a tag (`IMAGE:TAG@sha256:DIGEST`, the form that `bsod-runner.sh` from PR #64
passes by default). Any other reference, such as a tag alone, is refused in the `config` phase, before any cluster call or
file change. It is used only for the probe Pod and recorded unchanged in the metadata. Offline extraction selects its own image
(`BSOD_DET__GUEST_FS__CTR_IMG`).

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
| `BSOD_DET__GUEST_AGENT__BIN` | `python3 guest-agent.py` | Guest-agent command (tests use a stub) |

For `guest-agent.py`, preflight exports `BSOD_DET__NAMESPACE`, `BSOD_DET__VM__NAME`, `BSOD_DET__POD__NAME` and
`BSOD_DET__DOMAIN__NAME`, the same variables `watch-crash.sh` exports.

**Output**: the `--metadata` file (schema 2): `runId`, `outputDir`, `namespace`, `vm`, `launcherPod`, `domain`, `node`,
`guestPvc`, `diskName`, `diskTarget`, `memoryDumpPvc`, `snapshotClass`, `storageClass`, `storageProvisioner`, `storageSize`,
`volumeMode`, `recoveryImage`, `recoveryImageContract` (`bash+guestfish-v1`), `armedEpoch`, `preCrashInventory`
(`MEMORY.DMP` only) and `evidenceMount`
(`target`, `source`, `fsType`, `device`, `kind`, `id`). `evidenceMount.target` is the mount point that contains the evidence
directory, which can be a parent of it.

**Isolated tests**: the preflight cases in `test/test-rhov-reliability.bats` use stubbed `oc`, `virtctl`, `findmnt` and
guest-agent commands and an inert validator placeholder, and do not contact a cluster or a guest. Most cases run the in-tree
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
- Archive-only output has no loose EVTX or implicit unpacking. The extractor final validator is commented out, so missing/empty archives can return zero. The separate watcher `natural-rhov` validator still requires loose EVTX and can fail on a valid archive. The extractor no longer generates JSON or checksums.
- Do not invoke the commented final `reliability.py write-summary` call or write a fresh `extraction-summary.json`

**Output structure**:
```
guest-fs--crash-info--<partition>.tgz  (archive members: Windows/System32/winevt/Logs/*.evtx)
```

**Offline analysis**: EVTX files are archive members, not loose `guestFS_*` outputs. Unpack manually into a separate directory before opening them in Windows Event Viewer. Raw pagefile.sys bytes may be archived as MEMORY.DMP; this is not conversion or validation of a Windows dump. DedicatedDump.sys and Minidump/ are not requested; no platform-specific dump availability or verdict is promised here. KubeVirt memory capture is a separate fallible watcher operation.

**Environment Variables**:

| Variable | Purpose |
|---|---|
| `BSOD_DET__COMMAND__TIMEOUT` | Command timeout (default: 30s) |
| `BSOD_DET__GUEST_FS__CTR_IMG` | `virtctl guestfs` image; unset or empty uses the pinned tag, no legacy fallback |

---

### `guest-agent.py`

**Purpose**: Tunnel PowerShell commands into Windows VM via qemu-guest-agent.

**How it works**:
```
guest-agent.py <cmd>
  → oc exec virt-launcher-pod
    → virsh qemu-agent-command <domain> '<QMP JSON>'
      → qemu-guest-agent (Windows)
        → PowerShell / program execution
```

**Environment Variables** (re-read at resolve time, not just import time):

| Variable | Purpose |
|---|---|
| `BSOD_DET__VM__NAME` | Target VM name |
| `BSOD_DET__NAMESPACE` | Kubernetes namespace |
| `BSOD_DET__POD__NAME` | Virt-launcher pod (auto-resolved if unset) |
| `BSOD_DET__DOMAIN__NAME` | Libvirt domain name (auto-derived as `<ns>_<vm>`) |

**Subcommands**:
- `ping` — QGA liveness check
- `exec <program> [args]` — run and wait for output
- `exec-crash <program> [args]` — run crash command (handles disconnect as success)
- `psfile <local.ps1> [--companion ...] [-- args]` — upload and run PowerShell script
- `put <local> <guestpath>` — upload file
- `get <guestpath> <local>` — download file

---

### `collect-host-signals.sh`

**Purpose**: Parse host-side KVM/Hyper-V crash-correlation signals from pre-captured files.

**Called by**: `watch-crash.sh` → `CaptureHostSignals()` with `--log-file launcher-compute.log --domain-xml domain.xml`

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

### `parse-dump-header.sh`

**Purpose**: Extract Windows bugcheck code from a `.dmp` file header.

**Output**:
```json
{
  "ok": true,
  "totalDumps": 1,
  "dumps": [{
    "file": "vm-memory-windows.dmp",
    "bugCheckCode": "0x00000161",
    "bugCheckName": "LIVE_SYSTEM_DUMP",
    "parameters": ["0x0", "0x0", "0x0", "0x0"],
    "valid": true
  }]
}
```

**Note**: The current extractor does not call this parser or write parse-dump-header.json. Developers may run the parser separately against an independently obtained compatible dump; raw pagefile bytes renamed MEMORY.DMP are not a converted dump.

---

### `reliability.py`

**Purpose**: Artifact validation, evidence integrity, and summary generation.

**Commands**:
- `decision` — crash capture decision from QGA misses + domstate + pvpanic
- `progress-step` — advance dump write progress state machine
- `validate-artifact` — check individual file format (screenshot/memory/dump/evtx/json)
- `write-summary` — generate extraction-summary.json or evidence-summary.json
- `map-disk` — map libvirt disk target to VMI PVC

**Required artifact types per mode**:

| Mode | Required types |
|---|---|
| `intentional-rhov` | screenshot, memory, log, json |
| `natural-rhov` | screenshot, memory, evtx, log, json, checksums |
| `rhov-snapshot-recovery` | memory, evtx, log, json, checksums |

**Note**: `dump` is not a required type in these modes. The current extractor does not extract dumps; this policy is not a platform-availability guarantee.

**Manifest validation rules**:
- Log files (`.log`, `.xml`) — exempt from manifest (still being written at manifest time)
- `checksums.sha256` — exempt from manifest (cannot be in its own manifest)
- Summary files (`extraction-summary.json`, `evidence-summary.json`) — excluded from scan (generated after manifest)
- All other classified artifacts — must have manifest entry and matching hash

---

## Execution Flow (Intentional Crash)

Retired: preflight refuses `--require-trigger` and the validator stages nothing, so this flow stops in preflight's `args`
phase. It is kept here because `trigger-bsod-intentional.sh` is still on this branch's base (PR #64 removes it).

```
trigger-bsod-intentional.sh
  ├─ preflight-rhov.sh --require-trigger
  │    ├─ Evidence directory, run output, VM, storage, RBAC and recovery-image probe checks
  │    ├─ QGA ping (5 retries)
  │    ├─ validate-crash-settings.ps1 (read-only) → settings match
  │    └─ write recovery-metadata.json
  │
  ├─ Clear and verify stale guest dumps
  ├─ watch-crash.sh (background)
  │    ├─ Poll QGA every 5s
  │    ├─ Capture decision after QGA miss threshold plus domain/VMI/pod evidence, or current KubeVirt Panicked event
  │    ├─ CaptureScreenshot, CaptureMemory (→ vm-memory.elf.tar.gz)
  │    ├─ CaptureHostSignals
  │    ├─ WaitDumpMonitor (non-fatal on timeout)
  │    ├─ StopVM
  │    ├─ extract--guest-os--crash-info.sh
  │    │    ├─ Require target VM printableStatus Stopped
  │    │    ├─ Create guestfs-ntfs pod
  │    │    ├─ Detect Windows partition dynamically
  │    │    ├─ Independent readonly guestfish copy-out per file
  │    │    ├─ Stream mapped guest-fs--crash-info--<partition>.tgz
  │    │    └─ EXIT cleanup once (no final summary invocation)
  │    ├─ RestartVM
  │    └─ write evidence-summary.json
  │
  └─ Inject BSOD via guest-agent.py exec-crash notmyfaultc64.exe /crash <type> after watcher readiness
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

### watch-crash.sh

**Purpose**: Background BSOD detection, memory capture, and recovery orchestration.

#### Helper Functions

| Function | Purpose |
|----------|---------|
| `CleanupGuestfishCache()` | Remove leftover cache files (file.0x*) from libguestfs operations |
| `Die()` | Print fatal error and exit with code 1 |
| `RunTimed()` | Execute with timeout; TERM then KILL after 5s |
| `Oc()` | Wrapper around kubectl/oc with timeouts |
| `Log()` | Print timestamped message to stdout and pipeline log file |
| `RecordError()` | Append error to stage-errors.jsonl JSONL file and log |
| `Cleanup()` | EXIT trap: kill background processes, remove temp dirs, cleanup cache |
| `OnSignal()` | Signal trap: record interruption, exit with signal code |
| `PingOk()` | Check guest liveness via QGA ping (returns exit code 0/1) |
| `DomainState()` | Query libvirt domain state (running, crashed, paused, etc.) |
| `WriteSummary()` | Generate evidence-summary.json via reliability.py |
| `CaptureScreenshot()` | Capture BSOD screenshot via virtctl VNC (60s delay for VNC responsiveness) |
| `CaptureMemory()` | Orchestrate full memory dump: KubeVirt request → export → download via virtctl vmexport |
| `CaptureHostSignals()` | Capture domain XML, launcher logs, run host-signal parser |
| `ProgressSample()` | Poll disk write progress via virsh domstats; update state machine |
| `MonitorDumpProgress()` | Background loop: poll dump progress every N seconds until complete or timeout |
| `StartDumpMonitor()` | Validate baseline (must not be complete), start background monitor |
| `WaitDumpMonitor()` | Wait for background progress monitor to complete |
| `StopVM()` | Stop VM via virtctl stop, poll until phase=Succeeded/Failed |
| `RestartVM()` | Restart VM via virtctl start (unless --no-restart flag) |
| `Recover()` | Invoke extract--guest-os--crash-info.sh for offline NTFS extraction |
| `CrashResponse()` | Main orchestration: screenshot → memory → host signals → dump monitor → stop → recover → restart → summary |

#### Memory Dump Flow (CaptureMemory)

```
1. virtctl memory-dump get → KubeVirt freezes VM → writes ELF to PVC
2. Poll vm.status.memoryDumpRequest.phase until Completed
3. Clean up stale VirtualMachineExports on this PVC
4. Create new VirtualMachineExport (HTTP stream)
5. Poll until export.status.phase=Ready
6. virtctl vmexport download --format gzip → vm-memory.elf.tar.gz
7. Validate ELF structure
8. Delete VirtualMachineExport
9. virtctl memory-dump remove (cleanup association)
```

#### Main Watcher Loop (lines 421–449)

1. **Preflight check** (line 422): Ensure guest still responsive before arming
2. **Arm pvpanic event watcher** (lines 423–428): Background kubectl watch for "Panicked" events
3. **Signal readiness** (line 427): Write runId to --ready-file if specified
4. **Detection loop** (lines 430–446):
   - Ping guest every 5 seconds
   - On 2+ consecutive failures → collect corroborating evidence (pvpanic, VMI phase, pod status)
   - reliability.py decision returns "capture" or "continue"
   - If capture → invoke CrashResponse

#### Output Artifacts

```
bsod-screenshot.png           BSOD screenshot at crash
vm-memory.elf.tar.gz          Primary memory artifact (~1.5GB compressed)
domain-bsod.xml               Libvirt domain XML captured at crash moment (state=crashed/paused)
domain.xml                    Pre-crash backup from Phase 2b
host-signals.json             Host KVM diagnostics
launcher-compute.log          virt-launcher pod logs
watcher.log                   Full execution trace
stage-errors.jsonl            Per-stage error tracking
evidence-summary.json         Final pipeline verdict
```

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

### guest-agent.py

**Purpose**: Tunnel PowerShell commands into Windows VM via QEMU Guest Agent.

#### Key Functions

| Function | Purpose |
|----------|---------|
| `_oc()` | Execute OpenShift CLI command, return stdout or empty string |
| `_resolve_pod()` | Find virt-launcher pod for a given VM in namespace |
| `resolve_target()` | Auto-detect and populate NS, VM, POD, DOM from cluster; re-reads environment variables |
| `agent()` | Send QEMU agent command via virsh; return response payload JSON |
| `guest_exec()` | Execute program in guest; optionally wait for completion |
| `guest_exec_crash()` | Execute crash program; handle disconnect as success |
| `guest_put()` | Upload local file to guest (512KB chunks via base64) |
| `guest_get()` | Download guest file (1MB chunks, seek-based retries); auto-compress large files |
| `_print_exec_result()` | Output guest command results (stdout, stderr); return exit code |
| `_psfile_args()` | Parse companion file uploads and PowerShell arguments |
| `main()` | Parse CLI commands and dispatch to above functions |

#### Subcommands

| Command | Purpose |
|---------|---------|
| `ping` | QGA liveness check |
| `exec <prog> [args]` | Run and wait for output |
| `exec-crash <prog> [args]` | Run crash command (disconnect = success) |
| `psfile <script.ps1> [--companion LOCAL GUEST -- args]` | Upload + run PowerShell script |
| `put <local> <guestpath>` | Upload file |
| `get <guestpath> <local>` | Download file |

#### Environment Variables

- `BSOD_DET__VM__NAME`: Target VM name
- `BSOD_DET__NAMESPACE`: Kubernetes namespace
- `BSOD_DET__POD__NAME`: Virt-launcher pod (auto-resolved)
- `BSOD_DET__DOMAIN__NAME`: Libvirt domain (derived as `<ns>_<vm>` if unset)

#### Communication Path

```
guest-agent.py <cmd>
  → oc exec virt-launcher-pod
    → virsh qemu-agent-command <domain> '<QMP JSON>'
      → qemu-guest-agent (Windows)
        → PowerShell / program execution
```

---

### reliability.py

**Purpose**: Artifact validation, evidence integrity, and summary generation.

#### Key Functions

| Function | Purpose |
|----------|---------|
| `emit()` | Print JSON to stdout and exit with code |
| `crash_decision()` | Decide "capture" vs "observe" vs "fail" from QGA misses + domstate + pvpanic |
| `parse_domstats()` | Extract disk write bytes for target device from virsh domstats output |
| `domstats()` | Parse domstats from stdin; emit write bytes |
| `initial_progress_state()` | Create empty progress state machine for a disk device |
| `advance_progress()` | State machine: track write progress, detect quiescence, complete on idle |
| `progress_step()` | Load state, parse domstats from stdin, advance, save state, emit result |
| `progress_sequence()` | Validate progress across multiple domstats samples |
| `_validate_png()` | Verify PNG signature, chunk CRCs, IHDR, IEND structure |
| `_validate_ppm()` | Verify PPM (P3/P6) format header and dimensions |
| `_validate_elf()` | Validate ELF header, program header table extents, trailing zeros |
| `_validate_dump()` | Validate PAGEDU64 (Windows kernel dump) or MDMP (minidump) format |
| `_validate_evtx()` | Check EVTX magic header (ElfFile\x00) |
| `artifact_type()` | Classify and validate file format (screenshot/memory/dump/evtx/json) |
| `sha256_file()` | Compute SHA256 hash of a file |
| `validate_artifact()` | Validate single artifact file; emit format + hash |
| `classify()` | Classify file by name (screenshot, memory, evtx, json, log, checksums) |
| `write_summary()` | Load/validate manifest, scan artifacts, check required types, emit evidence-summary.json |
| `map_disk()` | Map libvirt disk target to VMI PVC by parsing domain XML + VMI spec |

#### Artifact Validation Modes

| Mode | Required artifact types |
|------|------------------------|
| `natural-rhov` | screenshot, memory, evtx, log, json, checksums |
| `intentional-rhov` | screenshot, memory, log, json |
| `rhov-snapshot-recovery` | memory, evtx, log, json, checksums |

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

---

### parse-dump-header.sh

**Purpose**: Extract Windows bugcheck code from crash dump file headers.

#### Helper Functions

| Function | Purpose |
|----------|---------|
| `Die()` | Print error and exit with code 2 |
| `ReadU32Le()` | Read little-endian uint32 at offset via Python binary read |
| `ReadU64Le()` | Read little-endian uint64 at offset via Python binary read |

#### Processing (lines 101–156)

1. **Verify PAGEDU64 signature** (lines 106–113): Check 8-byte magic header
2. **Extract header fields** (lines 115–120):
   - BugCheckCode (uint32 @ offset 0x38)
   - Parameters 1-4 (uint64 each @ 0x40, 0x48, 0x50, 0x58)
3. **Resolve to bugcheck name** (lines 122–129): Lookup in bugcheck-codes.json
4. **Emit JSON result** (lines 152–154):
   - List of processed dumps with codes, names, parameters
   - Warnings for missing codes or signature issues

#### Output

```json
{
  "ok": true,
  "totalDumps": 1,
  "dumps": [{
    "file": "...",
    "bugCheckCode": "0x...",
    "bugCheckName": "...",
    "parameters": ["0x...", ...],
    "valid": true
  }],
  "warnings": ["..."]
}
```
