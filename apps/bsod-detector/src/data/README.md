# Data — source-of-truth lookups

Shared lookup tables. `parse-dump-header.sh` and `collect-host-signals.sh` **read** their tables at run time;
`crash-control.json` is the desired crash-dump policy that the read-only guest validator of pull request #8 checks
(see below); `event-sources.json` is reference data only. Configuring the golden image is a separate step: its scripts
carry their own CrashControl values inline and do not read `crash-control.json`, and no test compares those values
with the table. If a table is wrong, fix it here and in any inline copy.

## Consumer context

| File | Consumed by |
|---|---|
| `bugcheck-codes.json` | Host-side scripts (parse-dump-header.sh) |
| `crash-control.json` | Guest-side desired policy, checked read-only by validate-crash-settings.ps1, which preflight-rhov.sh runs with it (pull requests #8 and #39, not yet in this branch's base); not read by the golden-image scripts |
| `event-sources.json` | Reference data only (no active script consumer) |
| `host-signals.json` | **Host-only** (collect-host-signals.sh) |

## Files

### `bugcheck-codes.json`
Bug-check (stop) code -> name + description. Keyed by canonical `0x`-prefixed
8-digit hex string.
- **Consumers:** dump parser, collector, any reporting step.
- Curated subset (test-harness codes + common real-world crashes). Extend as needed.

### `crash-control.json`
Crash-dump registry configuration under `CrashControl`, dump-type semantics, and
page-file requirements.
- **Validation contract (read-only, pull request #8):** `validate-crash-settings.ps1` loads this file (`-dataFile`) and
  - builds the desired values from `recommended.values`, with `CrashDumpEnabled` taken from the selected
    `crashDumpTypes` entry (`recommended.crashDumpType` unless `-dumpType` names another key); a `DedicatedDumpFile`
    listed in `recommended.values` is never treated as desired;
  - checks each desired value under `registryPath` for presence, registry type (strings as `ExpandString`, numbers as
    `DWord`) and value;
  - requires every name in `recommended.absentValues`, and always `DedicatedDumpFile`, to be absent;
  - reads `PagingFiles` from `pageFile.path` and `pageFile.value` and reports the page file adequate only for a `C:`
    entry whose initial and maximum sizes are both at least physical RAM plus 257 MB. The validator calculates that
    size itself; `pageFile.notes` is descriptive text and is not read;
  - reports mismatches and page-file adequacy in one JSON result. It never applies or repairs settings, never writes
    the registry, CIM or page file, and never reboots. Only with `-stageNotMyFault` does it download,
    signature-check and stage NotMyFault (without running it).
- **Preflight (pull request #39):** `preflight-rhov.sh` transfers this file to the guest
  (`BSOD_DET__CRASH_CONTROL__FILE` overrides the host path) and runs the validator with `-dataFile`. It accepts only
  exactly one successful validator JSON result (`script` is `validate-crash-settings.ps1`, `action` is `validated`,
  `ok` is true) with no mismatches, `AutoReboot` = 0 and an adequate page file, and stops the run otherwise; this
  preflight never changes crash settings. With `--require-trigger` it adds `-stageNotMyFault` and also requires a
  staged NotMyFault record, for explicit trigger readiness.
- **Status on this branch:** the validator and that preflight integration are in separate open pull requests (#8 and
  #39) and are not in this branch's base yet; this branch's `preflight-rhov.sh` does not run the validator.
- **Golden image:** configuring the guest is a separate step, and this file describes only the desired result.
  `golden-image-pre-reboot.ps1` and `golden-image-post-reboot.ps1` do not read it; on this branch the pre-reboot script
  sets and the post-reboot script requires `DedicatedDumpFile` (the pre-reboot script also writes `MinidumpDir` and
  creates a fixed 4096 MB page file), so an image they prepare does not meet this policy.

### `event-sources.json`
Crash-relevant event log `log` / `source` / `eventId` entries with meaning.
Covers traditional BugCheck events (System/1001), dirty shutdowns (6008),
boot markers (6009, 12, 13), Kernel-Power (41), WER buckets (Application/1001
including LiveKernelEvent), WHEA (18), and Kernel-LiveDump (System/1).
- **Consumers:** none in the active scripts; kept as reference for manual
  EventLog analysis (BugCheck, LiveKernelEvent, dirty shutdown).

### `host-signals.json`
Linux/KVM **host-side** crash-correlation signals invisible from inside the
guest: kernel-log grep patterns (e.g. Intel split-lock `#AC` traps) and the
Hyper-V enlightenment features (`tlbflush`, `ipi`, ...) to read from the libvirt
domain XML.
- **Consumers:** `src/scripts/collect-host-signals.sh` reads both `kernelLogSignals` and
  `hypervEnlightenments`. Each signal's `relatedBugCheck` must resolve in
  `bugcheck-codes.json`.

## Validation

Keep JSON valid and cross-references intact:

```bash
for f in src/data/*.json; do python3 -c "import json;json.load(open('$f'))" \
  && echo "OK  $f" || echo "BAD $f"; done

# every host-signals relatedBugCheck should exist in bugcheck-codes.json
python3 - <<'EOF'
import json
hs=json.load(open('src/data/host-signals.json'))['kernelLogSignals']
bc=set(json.load(open('src/data/bugcheck-codes.json'))['codes'])
bad=[s['id']+':'+s['relatedBugCheck'] for s in hs if s.get('relatedBugCheck') and s['relatedBugCheck'] not in bc]
print("MISSING:",bad) if bad else print("all host-signals relatedBugCheck values resolve")
EOF
```
