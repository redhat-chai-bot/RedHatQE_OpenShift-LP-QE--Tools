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
| `watch-crash.sh` | Standalone watcher, not used by `bsod-runner.sh`. Watch a Windows VM for a natural BSOD/freeze via `guest-agent.py` and collect evidence offline. |
| `bsod-watcher.sh` | Crash watcher run by `bsod-pipeline/bsod-runner.sh`: arms on preflight metadata, pings through `bridge--host-guest.py`, captures evidence, stops the VM and runs the offline extractor. |
| `preflight-rhov.sh` | Fail-closed platform/guest/RBAC/storage validation plus a short-lived recovery-image capability probe before arming. |
| `reliability.py` | Pure state-machine, disk-progress, artifact-signature, checksum, and summary primitives. |
| `extract--guest-os--crash-info.sh` | Snapshot-based RHOV recovery using pre-stop metadata and direct durable streams. |
| `collect-host-signals.sh` | Capture host-side crash-correlation signals (split-lock `#AC`, Hyper-V enlightenments). |

### Analyze
| File | Description |
|---|---|
| `parse-dump-header.sh` | Read bug-check code and parameters from a Windows crash dump header (no debugger). |

### Access / lifecycle
| File | Description |
|---|---|
| `bridge--host-guest.py` | qemu-guest-agent bridge (`ping`, `exec`, `put`, `psfile`) on an explicit, validated target; used by `bsod-watcher.sh`. |
| `guest-agent.py` | Drive a KubeVirt guest via the qemu-guest-agent; used by `preflight-rhov.sh`, `watch-crash.sh` and the `intentional`-mode guest commands of `bsod-runner.sh`. |

---

## src/scripts/guest/ — guest-side configuration (one-time setup)

| File | Description |
|---|---|
| `configure-dumps.ps1` | Configure CrashControl registry settings (`AutoReboot=0`, dump type). |
| `golden-image-pre-reboot.ps1` | Prepare the golden image before sealing: VirtIO drivers, guest agent, pvpanic, recovery disabled, crash-dump registry, pre-allocated `DedicatedDump.sys` and `pagefile.sys` (reboots at the end). |
| `golden-image-post-reboot.ps1` | Verify after that reboot that the golden-image crash settings are active; all checks must pass before sealing. |

---

## src/data/ — reference data

| File | Consumed by |
|---|---|
| `bugcheck-codes.json` | parse-dump-header.sh |
| `crash-control.json` | configure-dumps.ps1, preflight-rhov.sh |
| `event-sources.json` | Reference data only (no active script consumer) |
| `host-signals.json` | collect-host-signals.sh (host-only) |

---

## src/scripts/bsod-pipeline/ — pipeline entry point

Runs one evidence run against an explicitly disposable test VM. See
[`src/scripts/bsod-pipeline/README.md`](src/scripts/bsod-pipeline/README.md).

| File | Description |
|---|---|
| `bsod-runner.sh` | `--mode watch` (passive) or `--mode intentional <crashType>` (confirmed NotMyFault crash): preflight, `bsod-watcher.sh` armed, optional injection, then current-run summary and Stopped-VM checks. |
