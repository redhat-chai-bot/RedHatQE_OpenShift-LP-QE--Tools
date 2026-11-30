# Data — source-of-truth lookups

Shared lookup tables. `parse-dump-header.sh`, `collect-host-signals.sh` and `configure-dumps.ps1` **read** these at
run time; `event-sources.json` is reference data only. The golden-image scripts do not read `crash-control.json`: they
carry their own CrashControl values inline, no test compares those values with the table, and they currently differ
from it (see `crash-control.json` below). If a table is wrong, fix it here and in any inline copy.

## Consumer context

| File | Consumed by |
|---|---|
| `bugcheck-codes.json` | Host-side scripts (parse-dump-header.sh) |
| `crash-control.json` | Guest-side (configure-dumps.ps1 applies it, or checks it with -VerifyOnly); copied to the guest by preflight-rhov.sh, which runs configure-dumps.ps1 with it; not read by the golden-image scripts (inline values) |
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
- **Consumers:** `configure-dumps.ps1` writes `recommended.values` under `registryPath`, with `CrashDumpEnabled`
  taken from the selected `crashDumpTypes` entry, or with `-VerifyOnly` only reports whether the live values match.
  It also reports page-file adequacy from the `pageFile` location. `preflight-rhov.sh` copies this file to the guest
  (`BSOD_DET__CRASH_CONTROL__FILE` overrides the host path), runs `configure-dumps.ps1` with `-DataFile` in apply mode
  (without `-VerifyOnly`, so it writes the guest registry) and stops unless the values match, `AutoReboot` is 0, the
  page file is adequate and no reboot is required.
- **Not enforced yet:** no script reads `recommended.absentValues` (an existing `DedicatedDumpFile` is neither removed
  nor reported, and `configure-dumps.ps1` counts it as adequate dump storage), compares registry value types
  (`configure-dumps.ps1` compares values only), or checks the RAM plus 257 MB page-file size in `pageFile.notes`.
- **Inline copies:** `golden-image-pre-reboot.ps1` writes its own CrashControl values and `golden-image-post-reboot.ps1`
  checks its own expected values; neither reads this file. The pre-reboot script sets and the post-reboot script
  requires `DedicatedDumpFile`; the pre-reboot script also writes `MinidumpDir` and creates a fixed 4096 MB page file,
  so neither matches this table.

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
