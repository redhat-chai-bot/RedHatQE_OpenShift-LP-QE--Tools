# Data — source-of-truth lookups

Shared JSON tables for the BSOD detector. Scripts that need these values should read them from here; any inline
copy elsewhere has to be kept in sync by hand. Paths are relative to `apps/bsod-detector/`.

## Overview

| File | Contents | Role |
|---|---|---|
| `bugcheck-codes.json` | Bug-check (stop) code -> name and description | Stop-code name lookup; non-null `relatedBugCheck` values in `host-signals.json` must resolve in it |
| `crash-control.json` | Desired `CrashControl` registry values, values that must be absent, dump types, page-file location | Read by `src/scripts/guest/validate-crash-settings.ps1`; `src/scripts/host/preflight-rhov.sh` only copies it to the guest (see below) |
| `event-sources.json` | Crash-relevant Windows event log entries | Reference data only; not read at run time |
| `host-signals.json` | Host-side kernel-log patterns and Hyper-V enlightenments | Read by `src/scripts/host/collect-host-signals.sh` (host only) |

The Windows guest configuration script proposed in pull request #10 reads none of these files; see
[Windows guest configuration](#windows-guest-configuration).

## Files

### `bugcheck-codes.json`
Bug-check (stop) code -> name + description. `codes` is keyed by the canonical `0x`-prefixed 8-digit hex string;
each entry has `name` and `description`.
- Curated subset (test-harness codes + common real-world crashes). Extend as needed.
- Cross-check: every non-null `relatedBugCheck` in `host-signals.json` must be a key here (see
  [Validation](#validation)).

### `crash-control.json`
Crash-dump registry configuration under `CrashControl`, dump-type semantics, and page-file requirements.
- `registryPath`: the `CrashControl` registry key.
- `crashDumpTypes`: named dump types and their `CrashDumpEnabled` value.
- `recommended.crashDumpType` and `recommended.values`: the desired values. The validator takes `CrashDumpEnabled`
  from `crashDumpTypes.<recommended.crashDumpType>` (or `-dumpType`), not from `recommended.values`, so keep the two
  consistent. It expects numbers as `DWord` and strings as `ExpandString`.
- `recommended.absentValues`: names of `CrashControl` values that must not exist. The validator reports each one
  that is present as `must be absent`, and always checks `DedicatedDumpFile` this way, listed or not.
- `pageFile.path` and `pageFile.value`: where the `PagingFiles` registry value lives. The adequacy rule described in
  `pageFile.notes` (a `C:` entry whose initial and maximum sizes are both at least physical RAM + 257 MB) is coded in
  the validator, not read from this file.

Consumers on this branch:
- `validate-crash-settings.ps1` reads the file (`-dataFile`, or the repository copy when it runs from the repository
  layout). It compares the live registry with the desired values (value and registry type) and
  `recommended.absentValues` and reports mismatches in `mismatches` and `matchesRecommended`; page-file adequacy is
  reported separately in `pageFile.adequate`. It never writes the registry, CIM or page file and never reboots.
- No host script calls the validator yet. `preflight-rhov.sh` is still written to upload this file to the guest
  (`BSOD_DET__CRASH_CONTROL__FILE` overrides the path) for its default configuration script,
  `src/scripts/guest/configure-dumps.ps1`, which is not on this branch, so preflight stops before the upload unless
  `BSOD_DET__CONFIGURE__DUMPS` names an existing script.
  [Pull request #39](https://github.com/redhat-chai-bot/RedHatQE_OpenShift-LP-QE--Tools/pull/39) moves the
  preflight to the validator.

### `event-sources.json`
Crash-relevant event log `log` / `source` / `eventId` entries with their `meaning`.
Covers traditional BugCheck events (System/1001), dirty shutdowns (6008),
boot markers (6009, 12, 13), Kernel-Power (41), WER buckets (Application/1001
including LiveKernelEvent), WHEA (18), and Kernel-LiveDump (System/1).
- **Consumers:** none in the active scripts; kept as reference for manual
  EventLog analysis (BugCheck, LiveKernelEvent, dirty shutdown).

### `host-signals.json`
Linux/KVM **host-side** crash-correlation signals invisible from inside the guest: kernel-log patterns (e.g. Intel
split-lock `#AC` traps) and the Hyper-V enlightenment features (`tlbflush`, `ipi`, ...) to read from the libvirt
domain XML.
- `kernelLogSignals[]`: `id`, `pattern` (matched with `grep -P`) and an optional `relatedBugCheck`, plus
  descriptive fields.
- `hypervEnlightenments[]`: `name`, `risk` and `element` (the domain XML element; `name` when absent), plus
  descriptive fields.
- **Consumer:** `src/scripts/host/collect-host-signals.sh` reads both lists; `watch-crash.sh` runs it after it
  detects a crash or freeze. `BSOD_DET__HOST_SIGNALS__FILE` overrides the path. Each signal's `relatedBugCheck`
  must resolve in `bugcheck-codes.json`.

## Windows guest configuration

[Pull request #10](https://github.com/redhat-chai-bot/RedHatQE_OpenShift-LP-QE--Tools/pull/10), which is not part of
this branch, proposes a golden-image script, `src/scripts/guest/configure--OS.ps1`, that runs standalone inside the
Windows guest and is safe to run again. As proposed there:
- It reads no JSON configuration file, including those in this directory; its values are hard-coded in the script.
  Its only JSON is the one-line result object it prints.
- Those values match `recommended.values` in `crash-control.json`: `CrashDumpEnabled` 7, `AutoReboot` 0,
  `AlwaysKeepMemoryDump` 1, `Overwrite` 1 and `LogEvent` 1 as `DWord`, and `DumpFile` `%SystemRoot%\MEMORY.DMP` as
  `ExpandString`. It compares data only, so it does not correct the registry type of a value whose data already
  matches.
- It deletes the `DedicatedDumpFile` value if present, turns off the system-managed page file, and sets a single
  `pagefile.sys` entry on the system drive whose initial and maximum sizes are both at least RAM + 257 MB. The
  validator accepts only a `C:` entry, so the two agree only when the system drive is `C:`.

Because the script does not read `crash-control.json`, the two must be kept in sync by hand: a change to
`recommended.values` or `recommended.absentValues` needs the same change in the script, and a page-file rule change
must be made in both the script and the validator code. No test compares them. `validate-crash-settings.ps1` checks
a guest against `crash-control.json`, not against the script, regardless of how the guest was configured.

## Validation

Keep JSON valid and cross-references intact. The data tests need bats-core, jq, python3 and GNU grep
(`-P`); from `apps/bsod-detector/`:

```bash
bats test/test-json-validation.bats test/test-cross-references.bats
```

`test/run-tests.sh` runs them with the rest of the suite. Without bats-core, this subset of the checks runs from
`apps/bsod-detector/`:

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
