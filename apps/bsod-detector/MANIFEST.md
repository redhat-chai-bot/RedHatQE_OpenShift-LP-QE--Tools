# bsod-detector — File Manifest

A catalog of what ships in this tool and why each file is kept.

## Architecture

- **Offline-first:** the guest is a pure crash target. After a BSOD, the host
  stops the VM, mounts the disk via guestfs, and extracts dumps + event logs
  offline. No guest-side scripts, staging, or SSH needed for evidence collection.

---

## src/scripts/host/ — host-side detection, collection, analysis

### Detect / watch
| File | Description |
|---|---|
| `bsod-watcher.sh` | Crash watcher run by `bsod-pipeline/bsod-runner.sh`: arms on preflight metadata, pings through `bridge--host-guest.py`, captures evidence, stops the VM and runs the offline extractor. |
| `preflight-rhov.sh` | Fail-closed platform/guest/RBAC/storage validation plus a short-lived recovery-image capability probe before arming. |
| `reliability.py` | Pure state-machine, disk-progress, artifact-signature, checksum, and summary primitives. |
| `extract--guest-os--crash-info.sh` | Snapshot-based RHOV recovery using pre-stop metadata and direct durable streams. |
| `collect-host-signals.sh` | Capture host-side crash-correlation signals (split-lock `#AC`, Hyper-V enlightenments). |

### Access / lifecycle
| File | Description |
|---|---|
| `bridge--host-guest.py` | qemu-guest-agent bridge (`ping`, `exec`, `put`, `psfile`) on an explicit, validated target; used by `bsod-watcher.sh` and, for every guest call, `preflight-rhov.sh`. |

---

## src/scripts/guest/ — guest-side configuration and read-only validation

| File | Description |
|---|---|
| `configure--OS.ps1` | Prepare the golden image by hand: crash-dump registry values, a fixed page file of RAM + 257 MB, `DedicatedDumpFile` removed and, optionally, VirtIO storage drivers and the QEMU Guest Agent. |
| `validate-crash-settings.ps1` | Read-only check, run by `preflight-rhov.sh`, that the live crash settings and page file match `crash-control.json`; changes nothing. |

---

## src/data/ — reference data

| File | Consumed by |
|---|---|
| `bugcheck-codes.json` | Stop-code name reference; `relatedBugCheck` values in `host-signals.json` must resolve in it |
| `crash-control.json` | validate-crash-settings.ps1 (uploaded and run by preflight-rhov.sh) |
| `event-sources.json` | Reference data only (no active script consumer) |
| `host-signals.json` | collect-host-signals.sh (host-only) |

---

## src/scripts/bsod-pipeline/ — pipeline entry point

Runs one evidence run against an explicitly disposable test VM. See
[`src/scripts/bsod-pipeline/README.md`](src/scripts/bsod-pipeline/README.md).

| File | Description |
|---|---|
| `bsod-runner.sh` | Passive runs only (`--mode watch` optional; other modes and unsupported settings are refused): preflight, `bsod-watcher.sh` armed, then current-run summary and Stopped-VM checks. |

---

## src/spec/ — test VM templates

Templates for one disposable Windows test VM, rendered with `envsubst` and applied by an operator; no script in this
repository applies them. See [`src/spec/README.md`](src/spec/README.md).

| File | Description |
|---|---|
| `namespace.yaml` | Namespace with Pod Security labels. |
| `source-dv.yaml` | CDI DataVolume importing the Windows golden image from S3; the credentials Secret is created outside the repository. |
| `dv.yaml` | CDI DataVolume for the VM root disk, a CSI clone of the source; the only root-disk definition. |
| `vm-spec.yaml` | KubeVirt VirtualMachine: `runStrategy: Manual`, static `isa` panic device, UEFI Secure Boot, no cloud-init. |
