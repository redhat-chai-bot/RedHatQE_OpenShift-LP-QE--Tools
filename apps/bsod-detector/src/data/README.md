# Data — source-of-truth lookups

Shared JSON tables for the BSOD detector. Scripts that need these values should read them from here; any inline
copy elsewhere has to be kept in sync by hand. Paths are relative to `apps/bsod-detector/`.

## Files and their consumers on this branch

| File | Contents | Read at run time by |
|---|---|---|
| `bugcheck-codes.json` | Bug-check (stop) code -> name and description | `src/scripts/host/parse-dump-header.sh` |
| `crash-control.json` | Desired `CrashControl` registry values, values that must be absent, dump types, page-file location | `src/scripts/guest/validate-crash-settings.ps1`; `src/scripts/host/preflight-rhov.sh` only copies it to the guest (see below) |
| `event-sources.json` | Crash-relevant Windows event log entries | Nothing (reference data only) |
| `host-signals.json` | Host-side kernel-log patterns and Hyper-V enlightenments | `src/scripts/host/collect-host-signals.sh` (host only) |

No Windows guest configuration script on this branch reads these files; see
[Windows guest configuration](#windows-guest-configuration).

## Files

### `bugcheck-codes.json`
Bug-check (stop) code -> name + description. `codes` is keyed by the canonical `0x`-prefixed 8-digit hex string;
each entry has `name` and `description`.
- **Consumer:** `parse-dump-header.sh` looks up the `name` of the code found in each dump header. A code that is not
  listed gets a warning and a null name, and the script then reports `ok: false` and exits non-zero.
  `BSOD_DET__CODES__FILE` overrides the path.
- Curated subset (test-harness codes + common real-world crashes). Extend as needed.

### `crash-control.json`
Crash-dump registry configuration under `CrashControl`, dump-type semantics, and page-file requirements.
- `registryPath`: the `CrashControl` registry key.
- `crashDumpTypes`: named dump types and their `CrashDumpEnabled` value.
- `recommended.crashDumpType` and `recommended.values`: the desired values. The validator takes `CrashDumpEnabled`
  from `crashDumpTypes.<recommended.crashDumpType>` (or `-dumpType`), not from `recommended.values`, so keep the two
  consistent. It expects numbers as `DWord` and strings as `ExpandString`.
- `recommended.absentValues`: values that must not exist (`DedicatedDumpFile`; the validator requires it to be
  absent even if it is not listed).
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

The `_comment` and `notes` strings inside the file describe a golden image configured with exactly these values, with no
`DedicatedDumpFile` and a page file of RAM + 257 MB. The golden-image scripts on this branch differ (see below).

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

Golden-image configuration runs standalone inside the Windows guest, so it hard-codes its `CrashControl` and
page-file settings instead of reading `crash-control.json`. Whichever configuration script is used has to match this
table by hand: a change to `recommended.values` or `recommended.absentValues` here must be made in the guest
configuration script(s) too, and a page-file rule change also needs the validator code. No test on this branch
compares them. On this branch the golden-image scripts do not match; the script proposed in pull request #10 does.

### On this branch
`src/scripts/guest/` holds two golden-image scripts, a pre-reboot script and a post-reboot script. No script on this
branch calls them. The pre-reboot script writes the six `recommended.values`, but it also sets `MinidumpDir` and
sets `DedicatedDumpFile` to `C:\DedicatedDump.sys`, and registers a fixed 4096 MB `C:\pagefile.sys` instead of
RAM + 257 MB. The post-reboot script requires `DedicatedDumpFile` to be set. Because `DedicatedDumpFile` must be
absent, `validate-crash-settings.ps1` reports it as `must be absent` on a guest prepared this way.

### Proposed in pull request #10
[Pull request #10](https://github.com/redhat-chai-bot/RedHatQE_OpenShift-LP-QE--Tools/pull/10), which is not part of
this branch, replaces both golden-image scripts with one idempotent script, `src/scripts/guest/configure--OS.ps1`.
As proposed there:
- It reads no JSON configuration file, including those in this directory; its values are hard-coded in the script.
- Those values match this branch's `crash-control.json`: `CrashDumpEnabled` 7, `AutoReboot` 0,
  `AlwaysKeepMemoryDump` 1, `Overwrite` 1 and `LogEvent` 1 as `DWord`, and `DumpFile` `%SystemRoot%\MEMORY.DMP` as
  `ExpandString`. It compares data only, so it does not correct the registry type of a value whose data already
  matches.
- It removes `DedicatedDumpFile` and `C:\DedicatedDump.sys`, turns off the system-managed page file, and sets a
  `pagefile.sys` on the system drive whose initial and maximum sizes are both at least RAM + 257 MB (the validator
  accepts only a `C:` entry).
- On this branch, `validate-crash-settings.ps1` reads `crash-control.json` whichever script configured the guest,
  so it would check a guest prepared by `configure--OS.ps1` against this table, not against the script.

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
