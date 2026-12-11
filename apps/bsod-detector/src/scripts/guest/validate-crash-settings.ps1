<#
.SYNOPSIS
    Validate the guest's crash-dump settings against crash-control.json without changing them.

.DESCRIPTION
    Read-only check run before arming a crash test. It compares the desired CrashControl values in
    crash-control.json (value, registry type and key path) with the live registry, checks that
    values the frozen-VM flow requires to be absent (DedicatedDumpFile) are absent, and reports
    whether the configured page file meets the size the golden image sets (RAM + 257 MB). It
    never writes the registry, CIM or page file, never repairs anything and never reboots:
    configure--OS.ps1 configures these settings when the golden image is prepared.

    Runs on the guest VM. It only reads settings: it never downloads, stages, installs or runs
    any program.

.PARAMETER dumpType
    Validate against another key of crash-control.json .crashDumpTypes instead of
    .recommended.crashDumpType.

.PARAMETER dataFile
    Path to crash-control.json. Required when the script is copied outside its repository
    layout (for example through qemu-guest-agent).

.OUTPUTS
    One JSON object on stdout:
    {
      "ok": true,
      "action": "validated",
      "script": "validate-crash-settings.ps1",
      "requestedDumpType": "automatic",
      "registryPath": "HKLM:\\SYSTEM\\CurrentControlSet\\Control\\CrashControl",
      "desired": { "CrashDumpEnabled": 7, ... },
      "current": { "CrashDumpEnabled": 7, ... },      # live values; null when missing
      "mismatches": [ { "name": "...", "issue": "missing|wrong type|wrong value|must be absent|key missing",
                        "expected": ..., "actual": ..., "expectedType": "DWord", "actualType": "String" } ],
      "matchesRecommended": true,                     # no mismatches
      "pageFile": { "configured": "...", "adequate": true, "requiredMB": 16641 }
    }
    On failure: { "ok": false, "error": "...", "script": "validate-crash-settings.ps1" } with exit code
    2 (unknown dump type).
    A missing data file is a terminating error. A settings mismatch is reported in the JSON, not
    through the exit code.
#>
[CmdletBinding()]
param(
    [string]$dumpType,
    [string]$dataFile
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Emits failure JSON and exits.
function Fail ([string]$message, [int]$exitCode) {
    [ordered]@{ ok = $false; error = $message; script = 'validate-crash-settings.ps1' } | ConvertTo-Json -Depth 12
    exit $exitCode
}

# Diagnostics go to stderr; stdout carries only the JSON result.
function Write-StdErr ([string]$message) {
    [Console]::Error.WriteLine("validate-crash-settings.ps1: ${message}")
}

# Loads crash-control.json; without a path, the repository copy <app>\src\data\crash-control.json.
function Read-CrashControlData ([string]$path) {
    if (-not $path) {
        $appDir = Join-Path $PSScriptRoot '..\..\..'
        if (Test-Path $appDir) { $path = Join-Path (Resolve-Path $appDir) 'src\data\crash-control.json' }
    }
    if (-not $path) { throw 'No explicit data path is configured for crash-control.json' }
    if (-not (Test-Path $path)) { throw "Data file not found: ${path}" }
    Get-Content -Raw -Path $path | ConvertFrom-Json
}

# Returns nothing when the key or value is absent. The property check keeps StrictMode from
# throwing if Get-ItemProperty returns an object without that property.
function Get-RegValue ([string]$path, [string]$name) {
    $item = Get-ItemProperty -Path $path -Name $name -ErrorAction SilentlyContinue
    if ($item -and ($item.PSObject.Properties.Name -contains $name)) { $item.$name }
}

# The registry type of a value (DWord, ExpandString, String, ...), or nothing when it is absent.
function Get-RegValueKind ([string]$path, [string]$name) {
    $key = Get-Item -LiteralPath $path -ErrorAction SilentlyContinue
    if ($key -and ($key.GetValueNames() -contains $name)) { "$($key.GetValueKind($name))" }
}

# Get-ItemProperty returns REG_EXPAND_SZ data expanded, so expand both sides before comparing.
function Test-ValueMatch ($actual, $expected) {
    if ($null -eq $actual -or $null -eq $expected) { return $false }
    [Environment]::ExpandEnvironmentVariables($actual.ToString()) -eq [Environment]::ExpandEnvironmentVariables($expected.ToString())
}

# Fixed pagefile size in MB: physical RAM plus 257 MB, rounded once to a whole MB. Identical to
# Get-PageFileSizeMB in configure--OS.ps1, which configures it.
function Get-PagefileSizeMB ([int64]$memoryBytes) {
    [int64][math]::Round(($memoryBytes + 257MB) / 1MB, 0)
}

# Adequate = a PagingFiles entry on C: ("C:\<file> <initialMB> <maxMB>") whose initial and maximum
# sizes are both at least the required size: a dump is written into the space allocated at boot.
# System-managed entries (no sizes, or 0 0), other drives, missing entries and an unknown RAM size
# are not adequate.
function Test-PageFileAdequate ([string[]]$entryArr, $requiredMB) {
    if ($null -eq $requiredMB) { return $false }
    foreach ($entry in $entryArr) {
        $sizes = @(($entry -split '\s+') -match '^\d+$')
        if ($entry -like 'C:\*' -and $sizes.Count -ge 2 -and [int64]$sizes[0] -ge $requiredMB -and [int64]$sizes[1] -ge $requiredMB) {
            return $true
        }
    }
    $false
}

# The values to compare: recommended.values with CrashDumpEnabled taken from the selected dump
# type. DedicatedDumpFile is never a desired value (dumps go through the page file only), even if
# an older crash-control.json still lists it.
function Get-DesiredCrashControl ($recommendedValues, [int]$crashDumpEnabled) {
    $desired = [ordered]@{}
    foreach ($prop in $recommendedValues.PSObject.Properties) {
        if ($prop.Name -ne 'DedicatedDumpFile') { $desired[$prop.Name] = $prop.Value }
    }
    $desired['CrashDumpEnabled'] = $crashDumpEnabled
    $desired
}

# Values that must not exist: recommended.absentValues from the data file, and always
# DedicatedDumpFile.
function Get-RequiredAbsence ($recommended) {
    $names = @('DedicatedDumpFile')
    if ($recommended.PSObject.Properties.Name -contains 'absentValues') {
        foreach ($name in $recommended.absentValues) { if ($names -notcontains $name) { $names += $name } }
    }
    $names
}

# The fixed registry type configure--OS.ps1 writes: strings as REG_EXPAND_SZ, numbers as DWORD.
function Get-ExpectedValueKind ($value) {
    if ($value -is [string]) { 'ExpandString' } else { 'DWord' }
}

$cfg = Read-CrashControlData $dataFile

$type = if ($dumpType) { $dumpType } else { $cfg.recommended.crashDumpType }
$typeNames = $cfg.crashDumpTypes.PSObject.Properties.Name
if ($typeNames -notcontains $type) { Fail "Unknown dump type '${type}'. Valid: $($typeNames -join ', ')." 2 }
$crashDumpEnabled = [int]$cfg.crashDumpTypes.$type.CrashDumpEnabled

$regPath = $cfg.registryPath
$desired = Get-DesiredCrashControl $cfg.recommended.values $crashDumpEnabled
if ($cfg.recommended.values.PSObject.Properties.Name -contains 'DedicatedDumpFile') {
    Write-StdErr 'WARN: crash-control.json still recommends DedicatedDumpFile; it is validated as must-be-absent instead'
}
$absentNames = Get-RequiredAbsence $cfg.recommended

# Compare every desired value (presence, registry type, value) and every required absence.
$current = [ordered]@{}
$mismatches = @()
if (-not (Test-Path $regPath)) {
    $mismatches += [ordered]@{ name = $regPath; issue = 'key missing'; expected = 'present'; actual = $null; expectedType = $null; actualType = $null }
}
foreach ($name in $desired.Keys) {
    $expected = $desired[$name]
    $actual = Get-RegValue $regPath $name
    $actualType = Get-RegValueKind $regPath $name
    $expectedType = Get-ExpectedValueKind $expected
    $current[$name] = $actual
    $issue = if ($null -eq $actual) { 'missing' }
        elseif ($actualType -ne $expectedType) { 'wrong type' }
        elseif (-not (Test-ValueMatch $actual $expected)) { 'wrong value' }
    if ($issue) {
        $mismatches += [ordered]@{ name = $name; issue = $issue; expected = $expected; actual = $actual; expectedType = $expectedType; actualType = $actualType }
    }
}
foreach ($name in $absentNames) {
    $actual = Get-RegValue $regPath $name
    $current[$name] = $actual
    if ($null -ne $actual) {
        $mismatches += [ordered]@{ name = $name; issue = 'must be absent'; expected = $null; actual = $actual; expectedType = $null; actualType = (Get-RegValueKind $regPath $name) }
    }
}

$pfRaw = Get-RegValue $cfg.pageFile.path $cfg.pageFile.value
$pfEntries = @(if ($pfRaw) { $pfRaw })
$pfConfigured = if ($pfEntries.Count) { $pfEntries -join '; ' } else { $null }
# An unreadable, missing or non-positive memory size leaves requiredMB null (not adequate).
$requiredMB = $null
try {
    $ramBytes = (Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop).TotalPhysicalMemory
    if ($ramBytes -gt 0) {
        $requiredMB = Get-PagefileSizeMB $ramBytes
    } else {
        Write-StdErr "WARN: physical memory size is missing or not positive (TotalPhysicalMemory = '${ramBytes}')"
    }
} catch {
    Write-StdErr "WARN: cannot read physical memory size: $($_.Exception.Message)"
}
$isPfAdequate = Test-PageFileAdequate $pfEntries $requiredMB

$result = [ordered]@{
    ok                 = $true
    action             = 'validated'
    script             = 'validate-crash-settings.ps1'
    requestedDumpType  = $type
    registryPath       = $regPath
    desired            = $desired
    current            = $current
    mismatches         = $mismatches
    matchesRecommended = ($mismatches.Count -eq 0)
    pageFile           = [ordered]@{ configured = $pfConfigured; adequate = $isPfAdequate; requiredMB = $requiredMB }
}
$result | ConvertTo-Json -Depth 12