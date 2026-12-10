# Guest Scripts

PowerShell scripts that run **inside the Windows guest**. Paths are relative to `apps/bsod-detector/`.

| Script                        | Purpose                                                                                                                                                   | How it runs                                                                                                                           |
|-------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------|
| `configure--OS.ps1`           | Prepare the golden image: crash-dump registry values, page file and, optionally, the VirtIO storage drivers and the QEMU Guest Agent. Safe to run again.  | By hand in an elevated PowerShell session inside the guest. No script in this repository calls it.                                    |
| `validate-crash-settings.ps1` | Read-only check that the live crash-dump settings match `src/data/crash-control.json`; changes nothing.                                                   | `src/scripts/host/preflight-rhov.sh` through `bridge--host-guest.py psfile` in a passive run, else `guest-agent.py psfile` (or the `BSOD_DET__GUEST_AGENT__BIN` command) (see [Guest-agent communication](#guest-agent-communication)).   |

`configure--OS.ps1` replaces the earlier separate pre-reboot and post-reboot golden-image scripts, which are no longer
in this directory. Unlike those scripts, it does not install pvpanic, change the Windows recovery settings, set
`MinidumpDir` or restart Windows.

---

## `configure--OS.ps1`

### Prerequisites

- An elevated (Administrator) PowerShell session. The script writes `HKLM:` registry values and the
  `Win32_ComputerSystem` page-file setting but does not check elevation itself; without it, a needed registry or
  page-file write fails and the run reports `success: false`.
- Only with `-task` bit `0x01` or `0x02`: outbound HTTPS access to `fedorapeople.org` and to the hosts it redirects to.
  The script downloads the current `virtio-win.iso` from
  `https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/latest-virtio/virtio-win.iso`, following at most
  four redirects itself and switching each `http://` location to `https://`.

### Invocation and options

```powershell
# Crash-dump registry values and page file only (also the verification run after a restart)
.\configure--OS.ps1

# Also install the VirtIO storage drivers (0x01) and the QEMU Guest Agent (0x02)
.\configure--OS.ps1 -task 0x03
```

If the execution policy blocks the direct call, run it under the execution policy approved for that guest.

`-task` is an integer bit map (default `0x00`); other bits are ignored.

| Bit       | Extra task                                                                                                                                                                                                                                                            |
|-----------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `0x01`    | Install the `viostor` (VirtIO block) and `vioscsi` (VirtIO SCSI) drivers from the ISO with `pnputil /add-driver <inf> /install`. The script looks for `<driver>\w11\amd64\<driver>.inf` first, then for the first `amd64` copy of that `.inf` anywhere on the ISO.    |
| `0x02`    | Install `guest-agent\qemu-ga-x86_64.msi` from the ISO (`msiexec /i ... /quiet /norestart`), then require the `QEMU-GA` service, set it to start automatically, start it if needed and wait up to 30 seconds for it to run; the run fails if it does not.              |

### What it does

1. Reads the physical memory size and computes the page-file size: RAM + 257 MiB, rounded to whole MiB. The run fails
   if the size cannot be read.
2. Compares each `CrashControl` value (`HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl`) with the value below
   and writes only those whose data differs:

   | Value                  | Data                          | Type              |
   |------------------------|-------------------------------|-------------------|
   | `CrashDumpEnabled`     | `7` (automatic memory dump)   | `DWord`           |
   | `AutoReboot`           | `0`                           | `DWord`           |
   | `AlwaysKeepMemoryDump` | `1`                           | `DWord`           |
   | `Overwrite`            | `1`                           | `DWord`           |
   | `LogEvent`             | `1`                           | `DWord`           |
   | `DumpFile`             | `%SystemRoot%\MEMORY.DMP`     | `ExpandString`    |

3. Deletes `C:\DedicatedDump.sys` if it exists and removes the `DedicatedDumpFile` value.
4. Turns off automatic page-file management (`Win32_ComputerSystem.AutomaticManagedPagefile`) and replaces
   `PagingFiles` with the single entry `<system drive>\pagefile.sys <initial MiB> <maximum MiB>`, so page files on
   other drives are dropped. Both sizes are at least the computed size; larger sizes of an existing system-drive entry
   are kept. Nothing is written when the setting already matches.
5. If nothing so far needs a restart, checks that the active page file on the system drive is at least the computed
   size.
6. With bit `0x01` or `0x02` set: downloads the ISO to `%TEMP%\virtio-win.iso` (replacing any file of that name),
   mounts it, runs the selected installs, then dismounts and deletes it.
7. With `0x02`: checks the `QEMU-GA` service as described above.

The values are hard-coded in the script; it does not read `crash-control.json` or any other JSON configuration file.

### Output

Progress is written with `Write-Host`: section headers, a `Downloading ...` line and lines starting with `OK:` or
`WARN:`. A failure is written as `FAIL: <message>` to the error stream. The last line, also written with
`Write-Host`, is a compact JSON object (key order is not fixed):

| Field         | Meaning                                                                                                   |
|---------------|-----------------------------------------------------------------------------------------------------------|
| `success`     | `false` when a step failed; the script then exits with status 1.                                          |
| `needReboot`  | `true` when something the run changed or found needs a restart (see below).                               |
| `note`        | ``Reboot and re-run WITHOUT `-task TASK` to verify.``, `All settings verified.`, or the failure message.  |

Driver and MSI installation problems are reported as `WARN:` lines and do not set `success` to `false`. A download or
mount failure, a missing `QEMU-GA` service, or a service that is not running within 30 seconds does.

### Restart and re-run behavior

The script never restarts Windows. `needReboot` is `true` when the run:
- wrote a `CrashControl` value or removed `DedicatedDumpFile`,
- could not delete `C:\DedicatedDump.sys` (it may be locked until the restart),
- changed the page-file setting, or
- found the active page file missing or smaller than the computed size.

Golden-image workflow (a `watch`-mode preflight later runs the validator under the image's own PowerShell execution
policy, without an override, so that policy must allow the uploaded script):
1. Run `.\configure--OS.ps1`, with `-task` if the drivers or the guest agent are needed.
2. If it reports `success: false`, fix the cause given in `note` and run it again with the same `-task`.
3. If it reports `needReboot: true`, restart Windows yourself and run `.\configure--OS.ps1` again without `-task`.
   The run is complete when it reports `success: true` and `needReboot: false` (`note`: `All settings verified.`).
4. If a run after a restart still reports `needReboot: true`, its output shows why: `OK: <name> := <value>` or
   `OK: Removed ...` for a registry change, and `WARN:` for a locked `C:\DedicatedDump.sys` or a page file that is not
   active or too small. A page-file setting change prints no line of its own. A page file that stays inactive or too
   small is reported on every run.

Re-runs change only what differs: matching values are reported as `OK: <name> == <value>` and not written again.
Every run with bit `0x01` or `0x02` set downloads the ISO again.

### Limitations

- A run without `-task` does not check the drivers or the `QEMU-GA` service.
- Installer exit codes `1641` and `3010` are accepted as success and do not set `needReboot`.
- Only `amd64` driver builds are looked for. The ISO is the current `latest-virtio` build, and the script checks no
  checksum of it.
- Values are compared by data only, so a value whose data already matches keeps its existing registry type.
- Preflight never applies these settings. It only checks them with `validate-crash-settings.ps1` and stops when they
  do not match `crash-control.json`, so run this script (and restart Windows when it asks) before arming a test.

---

## `validate-crash-settings.ps1`

**Purpose**: Before a test is armed, check without changing anything that the live crash-dump settings match
`crash-control.json`. It never writes the registry, CIM or page file, never reboots, and never downloads, stages,
installs or runs any program.

**Called by**: `preflight-rhov.sh`, which uploads the script and `crash-control.json` to `C:\Windows\Temp\` and runs it
with `-dataFile C:\Windows\Temp\crash-control.json`. `BSOD_DET__VALIDATE__CRASH_SETTINGS` (the file must be named
`validate-crash-settings.ps1`) and `BSOD_DET__CRASH_CONTROL__FILE` override the two host paths.

**Parameters**:
- `-dumpType <name>`: a key of `crashDumpTypes` in `crash-control.json`; defaults to `recommended.crashDumpType`.
  An unknown name prints `{ "ok": false, "error": ..., "script": "validate-crash-settings.ps1" }` and exits with
  status 2.
- `-dataFile <path>`: path to `crash-control.json`; required when the script is copied outside the repository layout.
  A missing data file stops the script with a PowerShell error and no JSON.

**What it checks** under `registryPath`:
- every value in `recommended.values`, with `CrashDumpEnabled` taken from the selected dump type: present, of the
  registry type `configure--OS.ps1` writes (strings `ExpandString`, numbers `DWord`) and equal after environment
  variable expansion;
- `DedicatedDumpFile` and every name in `recommended.absentValues` absent (a `DedicatedDumpFile` still listed in
  `recommended.values` is validated as must-be-absent, with a warning on stderr);
- the page file: adequate only for a `C:` entry in `PagingFiles` whose initial and maximum sizes are both at least
  guest RAM + 257 MB (`requiredMB`). System-managed, missing, smaller or other-drive entries, or an unreadable RAM
  size, are not adequate. `pageFile.notes` is descriptive and not read.

A mismatch is reported in the JSON, not through the exit status. Preflight accepts exactly one JSON document with
`script` `validate-crash-settings.ps1`, `action` `validated`, `ok`, `matchesRecommended` and `pageFile.adequate` true
and `current.AutoReboot` 0.

Values in `crash-control.json`, compared with what `configure--OS.ps1` writes:

| Value                     | `crash-control.json`                          | `configure--OS.ps1`                       |
|---------------------------|-----------------------------------------------|-------------------------------------------|
| `CrashDumpEnabled`        | `7` (`automatic`)                             | `7`                                       |
| `AutoReboot`              | `0`                                           | `0`                                       |
| `AlwaysKeepMemoryDump`    | `1`                                           | `1`                                       |
| `Overwrite`               | `1`                                           | `1`                                       |
| `LogEvent`                | `1`                                           | `1`                                       |
| `DumpFile`                | `%SystemRoot%\MEMORY.DMP`                     | `%SystemRoot%\MEMORY.DMP`                 |
| `DedicatedDumpFile`       | Must be absent                                | Removed, file deleted                     |
| Page file                 | `C:` entry of at least RAM + 257 MiB          | `pagefile.sys` of at least RAM + 257 MiB  |

**Output JSON** (abridged):
```
{
  "ok": true,
  "action": "validated",
  "script": "validate-crash-settings.ps1",
  "requestedDumpType": "automatic",
  "desired": { "CrashDumpEnabled": 7, ... },
  "current": { "CrashDumpEnabled": 7, "AutoReboot": 0, ... },
  "mismatches": [],
  "matchesRecommended": true,
  "pageFile": { "configured": "...", "adequate": true, "requiredMB": 16641 }
}
```

The script needs PowerShell on Windows; the offline test suite checks only its read-only contract (no download,
staging, registry-write or reboot code) and runs preflight against stubbed validator output.

---

## Guest-agent communication

How `preflight-rhov.sh` runs `validate-crash-settings.ps1` in a passive run (no `--require-trigger` and no
`BSOD_DET__GUEST_AGENT__BIN`):

```
host: bridge--host-guest.py psfile validate-crash-settings.ps1 --companion crash-control.json C:\Windows\Temp\crash-control.json -- -dataFile C:\Windows\Temp\crash-control.json
  ↓
oc exec virt-launcher-<vm>-<hash> -c compute
  ↓
virsh qemu-agent-command <ns>_<vm> '<QMP JSON>'
  ↓
qemu-guest-agent (Windows service)
  ↓
powershell.exe -NoProfile -File C:\Windows\Temp\validate-crash-settings.ps1 -dataFile C:\Windows\Temp\crash-control.json
  ↓
stdout/stderr captured → returned to host
```

The bridge adds no execution-policy override, so the guest's configured PowerShell execution policy applies: it must
let the uploaded validator run. A policy that blocks it stops preflight, with PowerShell's refusal on the line before
`guest crash-setting validation failed (passive run: the guest execution policy applies, nothing is bypassed; a refusal shows above)`, and there is no retry through
`guest-agent.py`. A `--require-trigger` run still uses `guest-agent.py psfile`, which runs the script with
`-ExecutionPolicy Bypass`, and an explicit `BSOD_DET__GUEST_AGENT__BIN` command is used as it is.

Scripts run this way run as `NT AUTHORITY\SYSTEM`: full Windows privilege, no interactive input.

## Related

- `src/data/crash-control.json`: recommended values and required absences read by `validate-crash-settings.ps1`.
- `src/scripts/host/bridge--host-guest.py`: guest-agent bridge used by a passive preflight.
- `src/scripts/host/guest-agent.py`: execution tunnel used by a `--require-trigger` preflight.
- `src/scripts/host/preflight-rhov.sh`: runs `validate-crash-settings.ps1` and validates its output.
