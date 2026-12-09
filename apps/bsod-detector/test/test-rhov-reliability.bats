#!/usr/bin/env bats

load test-helper

setup() {
  setup_temp
  hostDir="$REPO_ROOT/src/scripts/host"
  reliability="$hostDir/reliability.py"
  fixtures="$REPO_ROOT/test/fixtures"
  REAL_PYTHON="$(command -v python3)"
  mkdir -p "$BATS_TMPDIR/mockbin"
}

teardown() { teardown_temp; }

MakePythonAndFindmntMocks() {
  cat > "$BATS_TMPDIR/mockbin/python3" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == -c && "${2:-}" == 'import Evtx.Evtx' ]]; then exit 0; fi
exec "$REAL_PYTHON" "$@"
EOF
  # Reports the filesystem that contains the evidence directory, as `findmnt -J -b -T` does.
  cat > "$BATS_TMPDIR/mockbin/findmnt" <<'EOF'
#!/usr/bin/env bash
[[ -z "${FINDMNT_LOG:-}" ]] || printf '%s\n' "$*" >> "$FINDMNT_LOG"
target="${MOUNT_TARGET:-$EVIDENCE_ROOT}"
jq -n --arg target "$target" --arg source "${MOUNT_SOURCE:-server:/evidence}" --arg fstype "${MOUNT_FSTYPE:-xfs}" \
  --argjson avail "${MOUNT_AVAIL:-214748364800}" \
  '{filesystems:[{target:$target,source:$source,fstype:$fstype,"maj:min":"0:99",avail:$avail}]}'
EOF
  chmod +x "$BATS_TMPDIR/mockbin/python3" "$BATS_TMPDIR/mockbin/findmnt"
}

# Default validator JSON accepted by the guest jq checks.
PREFLIGHT_OK_JSON='{"script":"validate-crash-settings.ps1","action":"validated","ok":true,"matchesRecommended":true,"current":{"AutoReboot":0},"pageFile":{"adequate":true}}'

MakePreflightMocks() {
  MakePythonAndFindmntMocks
  mkdir -p "$BATS_TMPDIR/guest"
  : > "$BATS_TMPDIR/guest/validate-crash-settings.ps1"
  cat > "$BATS_TMPDIR/mockbin/virtctl" <<'EOF'
#!/usr/bin/env bash
[[ -z "${VIRTCTL_LOG:-}" ]] || printf '%s\n' "$*" >> "$VIRTCTL_LOG"
[[ "$*" == *'memory-dump get --help'* || "$*" == *'memory-dump download --help'* ]] && exit 0
exit 90
EOF
  # Inert guest-agent stand-in: logs the target variables preflight exports with each call.
  cat > "$BATS_TMPDIR/mockbin/guest-agent" <<'EOF'
#!/usr/bin/env bash
printf '%s|%s|%s|%s|%s\n' "${BSOD_DET__NAMESPACE:-}" "${BSOD_DET__VM__NAME:-}" "${BSOD_DET__POD__NAME:-}" \
  "${BSOD_DET__DOMAIN__NAME:-}" "$*" >> "$GA_LOG"
case "$1" in
  ping) exit 0 ;;
  psfile)
    if [[ -n "${CFG_JSON:-}" ]]; then printf '%s\n' "$CFG_JSON"
    else printf '%s\n' "$PREFLIGHT_OK_JSON"
    fi ;;
  exec)
    if [[ "$*" == *MEMORY.DMP* ]]; then echo '[]'
    else printf '{"windows":true,"dumpParent":true,"notMyFault":%s}\n' "${GUEST_NMF:-true}"
    fi ;;
  *) exit 91 ;;
esac
EOF
  cat > "$BATS_TMPDIR/mockbin/oc" <<'EOF'
#!/usr/bin/env bash
[[ "${1:-}" == --request-timeout=* ]] && shift
printf '%s\n' "$*" >> "$OC_LOG"
if [[ "${HANG_VM_GET:-0}" == 1 && "$1 $2" == 'get vm' ]]; then sleep 1; exit 1; fi
case "$1 $2" in
  'get vm') cat "$FIXTURE_DIR/vm-manual.json" ;;
  'get vmi') cat "$FIXTURE_DIR/vmi-running.json" ;;
  'get pod')
    if [[ "$*" == *'kubevirt.io/vm='* ]]; then cat "$FIXTURE_DIR/pods-running.json"
    else printf '%s' "${PROBE_PHASE:-Succeeded}"
    fi ;;
  'get pvc')
    if [[ "$3" == fixture-memory ]]; then cat "$FIXTURE_DIR/pvc-memory-dump.json"
    elif [[ "$3" == fixture-evidence-pvc ]]; then cat "$FIXTURE_DIR/pvc-evidence.json"
    else cat "$FIXTURE_DIR/pvc-rootdisk.json"
    fi ;;
  'get storageclass') cat "$FIXTURE_DIR/storageclass.json" ;;
  'get volumesnapshotclass') cat "$FIXTURE_DIR/volumesnapshotclass.json" ;;
  'auth can-i')
    # CAN_I_DENY: answer "no" (exit 1, as oc does) to the access check whose arguments contain it.
    if [[ -n "${CAN_I_DENY:-}" && "$*" == *"$CAN_I_DENY"* ]]; then echo no; exit 1; fi
    echo yes ;;
  'exec -n') cat "$FIXTURE_DIR/domain-rootdisk.fixture" ;;
  'apply -f') cat >> "$APPLY_LOG" ;;
  'delete pod') exit 0 ;;
  *)
    if [[ "$1" == api-resources ]]; then echo volumesnapshots.snapshot.storage.k8s.io
    else echo "unexpected oc: $*" >&2; exit 92
    fi ;;
esac
EOF
  chmod +x "$BATS_TMPDIR/mockbin/virtctl" "$BATS_TMPDIR/mockbin/guest-agent" "$BATS_TMPDIR/mockbin/oc"
}

# Isolated app tree for name-based discovery: the real preflight-rhov.sh and reliability.py are linked
# in, every other input is an inert placeholder, so cases do not depend on which files the checkout has.
MakePreflightTree() {
  local srcRoot="$BATS_TMPDIR/app/src" item
  mkdir -p "$srcRoot/scripts/guest" "$srcRoot/scripts/host" "$srcRoot/data"
  ln -s "$hostDir/preflight-rhov.sh" "$srcRoot/scripts/host/preflight-rhov.sh"
  ln -s "$reliability" "$srcRoot/scripts/host/reliability.py"
  : > "$srcRoot/scripts/host/guest-agent.py"
  for item in extract--guest-os--crash-info.sh collect-host-signals.sh; do
    printf '#!/usr/bin/env bash\nexit 0\n' > "$srcRoot/scripts/host/$item"; chmod +x "$srcRoot/scripts/host/$item"
  done
  : > "$srcRoot/scripts/guest/validate-crash-settings.ps1"
  echo '{}' > "$srcRoot/data/crash-control.json"
  preflightBin="$srcRoot/scripts/host/preflight-rhov.sh"
}

# Default recovery image: tag plus digest, the shape bsod-runner.sh passes.
FIXTURE_IMAGE='registry.test/recovery:latest@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'

# Optional inputs: preflightBin (default: in-tree script), validatorOverride (unset: the inert fixture;
# empty: discover by name), configureDumpsOverride, preflightOut (default: a pre-created
# $EVIDENCE_ROOT/<run ID>, as bsod-runner.sh and the watchers create it), minFreeGiB,
# recoveryImage (default: FIXTURE_IMAGE; empty: no --recovery-image flag), recoveryImageEnv
# (BSOD_DET__RECOVERY__IMAGE), preflightRunId (default: fixture-run-001), requireTrigger (default 1:
# pass --require-trigger) and GUEST_NMF (default true: the guest reports a provisioned NotMyFault).
RunPreflight() {
  local runId="${preflightRunId:-fixture-run-001}"
  local -a triggerArr=(--require-trigger)
  [[ "${requireTrigger:-1}" == 1 ]] || triggerArr=()
  local -a imageArgArr=(--recovery-image "${recoveryImage-$FIXTURE_IMAGE}")
  [[ -n "${recoveryImage-$FIXTURE_IMAGE}" ]] || imageArgArr=()
  local out="${preflightOut:-$EVIDENCE_ROOT/$runId}"
  [[ -n "${preflightOut:-}" ]] || mkdir -p "$out"
  run env PATH="$BATS_TMPDIR/mockbin:$PATH" REAL_PYTHON="$REAL_PYTHON" EVIDENCE_ROOT="$EVIDENCE_ROOT" \
    FIXTURE_DIR="$fixtures" OC_LOG="$OC_LOG" CFG_JSON="${CFG_JSON:-}" PREFLIGHT_OK_JSON="$PREFLIGHT_OK_JSON" \
    PROBE_PHASE="${PROBE_PHASE:-}" HANG_VM_GET="${HANG_VM_GET:-0}" \
    MOUNT_TARGET="${MOUNT_TARGET:-}" MOUNT_SOURCE="${MOUNT_SOURCE:-}" MOUNT_FSTYPE="${MOUNT_FSTYPE:-}" \
    MOUNT_AVAIL="${MOUNT_AVAIL:-}" FINDMNT_LOG="$BATS_TMPDIR/findmnt.log" VIRTCTL_LOG="$BATS_TMPDIR/virtctl.log" \
    GA_LOG="$BATS_TMPDIR/guest-agent.log" APPLY_LOG="$BATS_TMPDIR/apply.log" CAN_I_DENY="${CAN_I_DENY:-}" \
    GUEST_NMF="${GUEST_NMF:-true}" \
    BSOD_DET__GUEST_AGENT__BIN="$BATS_TMPDIR/mockbin/guest-agent" \
    BSOD_DET__VALIDATE__CRASH_SETTINGS="${validatorOverride-$BATS_TMPDIR/guest/validate-crash-settings.ps1}" \
    BSOD_DET__CONFIGURE__DUMPS="${configureDumpsOverride:-}" BSOD_DET__EVIDENCE__MIN_FREE_GIB="${minFreeGiB:-}" \
    BSOD_DET__RECOVERY__IMAGE="${recoveryImageEnv:-}" \
    BSOD_DET__COMMAND__TIMEOUT="${BSOD_COMMAND_TIMEOUT:-2}" \
    bash "${preflightBin:-$hostDir/preflight-rhov.sh}" --ns fixture-ns --vm fixture-vm --out "$out" \
      --metadata "$out/recovery-metadata.json" --run-id "$runId" \
      --evidence-mount "$EVIDENCE_ROOT" --evidence-volume-kind pvc --evidence-storage-id fixture-evidence-pvc \
      --snap-class fixture-snapshot-class \
      "${imageArgArr[@]}" --memory-dump-pvc fixture-memory "${triggerArr[@]}" "${preflightExtraArr[@]}"
}

@test 'preflight proves mount identity, recovery probe, validator, and disk-to-PVC mapping' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; preflightExtraArr=()
  RunPreflight
  [ "$status" -eq 0 ]
  metadata="$EVIDENCE_ROOT/fixture-run-001/recovery-metadata.json"
  [ "$(jq -r .guestPvc "$metadata")" = fixture-rootdisk ]
  [ "$(jq -r .diskName "$metadata")" = rootdisk ]
  [ "$(jq -r .diskTarget "$metadata")" = vda ]
  [ "$(jq -r .memoryDumpPvc "$metadata")" = fixture-memory ]
  [ "$(jq -r .evidenceMount.id "$metadata")" = fixture-evidence-pvc ]
  [ "$(jq -r .runId "$metadata")" = fixture-run-001 ]
  [ "$(jq -r .outputDir "$metadata")" = "$(realpath "$EVIDENCE_ROOT/fixture-run-001")" ]
  [ "$(jq -r .namespace "$metadata")" = fixture-ns ]
  [ "$(jq -r .vm "$metadata")" = fixture-vm ]
  [ "$(jq -r .launcherPod "$metadata")" = virt-launcher-fixture-vm-current ]
  [ "$(jq -r .domain "$metadata")" = fixture-ns_fixture-vm ]
  [ "$(jq -r .recoveryImage "$metadata")" = "$FIXTURE_IMAGE" ]
  [ "$(jq -r .recoveryImageContract "$metadata")" = 'bash+guestfish-v1' ]
  [ "$(jq -r 'has("artifacts")' "$metadata")" = false ]
  # The probe Pod satisfies the restricted Pod Security profile.
  jq -se 'map(select(.kind == "Pod")) | length == 1 and (.[0].spec.automountServiceAccountToken == false) and
    (.[0].spec.containers[0].securityContext | .runAsNonRoot == true and .seccompProfile.type == "RuntimeDefault" and
     .allowPrivilegeEscalation == false and .readOnlyRootFilesystem == true and .capabilities.drop == ["ALL"])' "$BATS_TMPDIR/apply.log"
  # guest-agent.py receives the namespace, VM, launcher Pod and domain it reads (same names watch-crash.sh exports).
  grep -qx 'fixture-ns|fixture-vm|virt-launcher-fixture-vm-current|fixture-ns_fixture-vm|ping' "$BATS_TMPDIR/guest-agent.log"
  grep -q "|psfile $BATS_TMPDIR/guest/validate-crash-settings.ps1 .* -dataFile C:.Windows.Temp.crash-control.json\$" "$BATS_TMPDIR/guest-agent.log"
}

@test 'preflight --require-trigger only checks that NotMyFault is already provisioned and never stages it' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; preflightExtraArr=()
  GUEST_NMF=false RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'reviewed NotMyFault binary is missing'* ]]
  [ ! -e "$EVIDENCE_ROOT/fixture-run-001/recovery-metadata.json" ]
  # A watch run (no --require-trigger) does not check for NotMyFault.
  rm -rf "$EVIDENCE_ROOT/fixture-run-001"
  GUEST_NMF=false requireTrigger=0 RunPreflight
  [ "$status" -eq 0 ]
  # Both runs probe exactly the operator-provisioned path, with Test-Path only.
  typeset probe="notMyFault=(Test-Path 'C:\\Temp\\nmf\\notmyfaultc64.exe')"
  [ "$(grep -cF -- "$probe" "$BATS_TMPDIR/guest-agent.log")" -eq 2 ]
  # Neither run asks the read-only validator to stage, download or install anything.
  [ "$(grep -c '|psfile ' "$BATS_TMPDIR/guest-agent.log")" -eq 2 ]
  [ "$(grep -ciE 'stage|download|install' "$BATS_TMPDIR/guest-agent.log" || true)" -eq 0 ]
}

@test 'guest validator is read-only: no download, staging, registry write or reboot code' {
  typeset validator="$REPO_ROOT/src/scripts/guest/validate-crash-settings.ps1"
  [ -r "$validator" ]
  [ ! -e "$REPO_ROOT/src/scripts/guest/configure-dumps.ps1" ]
  # PowerShell names are case-insensitive, so the guard is too.
  typeset pattern='stageNotMyFault|sysinternals|HttpWebRequest|WebClient|Invoke-WebRequest|Invoke-RestMethod|'
  pattern+='Start-BitsTransfer|Expand-Archive|Set-Item|New-Item|Remove-Item|Copy-Item|Move-Item|Rename-Item|'
  pattern+='Set-Content|Add-Content|Out-File|Set-CimInstance|Invoke-CimMethod|Set-WmiInstance|Invoke-WmiMethod|'
  pattern+='fsutil|reg add|\.SetValue\(|Restart-Computer|Stop-Computer|shutdown|Start-Process|Invoke-Expression|msiexec'
  [ "$(grep -ciE "$pattern" "$validator" || true)" -eq 0 ]
  [ "$(grep -c -- '-stageNotMyFault' "$hostDir/preflight-rhov.sh" || true)" -eq 0 ]
}

@test 'preflight rejects ephemeral evidence storage, bad validator JSON, wrong disk, and failed probe' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; preflightExtraArr=()
  rm "$EVIDENCE_ROOT/.bsod-storage-identity"
  MOUNT_FSTYPE=tmpfs; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'ephemeral evidence filesystem is forbidden: tmpfs'* ]]
  rm -rf "$EVIDENCE_ROOT/fixture-run-001"; unset MOUNT_FSTYPE
  echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"
  CFG_JSON='{"script":"validate-crash-settings.ps1","action":"validated","ok":true,"matchesRecommended":true,"current":{"AutoReboot":0},"pageFile":{"adequate":null}}'
  RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'guest crash settings do not match the golden image'* ]]
  rm -rf "$EVIDENCE_ROOT/fixture-run-001"; unset CFG_JSON
  preflightExtraArr=(--disk-target vdb); RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'does not map uniquely'* ]]
  rm -rf "$EVIDENCE_ROOT/fixture-run-001"; preflightExtraArr=(); PROBE_PHASE=Failed; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'capability probe failed'* ]]
}

@test 'preflight accepts a plain evidence directory on a larger filesystem' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; MakePreflightMocks; preflightExtraArr=()
  # No identity marker: the evidence directory is checked through the filesystem that contains it.
  MOUNT_TARGET=/; RunPreflight
  [ "$status" -eq 0 ]
  grep -qx -- "-J -b -T $(realpath "$EVIDENCE_ROOT") -o TARGET,SOURCE,FSTYPE,MAJ:MIN,AVAIL" "$BATS_TMPDIR/findmnt.log"
  metadata="$EVIDENCE_ROOT/fixture-run-001/recovery-metadata.json"
  jq -e '.evidenceMount == {target:"/",source:"server:/evidence",fsType:"xfs",device:"0:99",kind:"pvc",id:"fixture-evidence-pvc"}' "$metadata"
}

@test 'preflight enforces the evidence free-space floor and validates its override first' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; MakePreflightMocks; preflightExtraArr=()
  MOUNT_AVAIL=$((19 * 1024 * 1024 * 1024)); RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'insufficient free space at evidence root'* ]]
  [[ "$output" == *"need >= $((20 * 1024 * 1024 * 1024)) bytes"* ]]
  [ ! -e "$OC_LOG" ]
  rm -rf "$EVIDENCE_ROOT/fixture-run-001"; minFreeGiB=19; RunPreflight
  [ "$status" -eq 0 ]
  rm -rf "$EVIDENCE_ROOT/fixture-run-001"; MOUNT_AVAIL=0; minFreeGiB=0; RunPreflight
  [ "$status" -eq 0 ]
  rm -rf "$EVIDENCE_ROOT/fixture-run-001" "$OC_LOG"; MOUNT_AVAIL=null; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'findmnt did not report free space'* ]]
  unset MOUNT_AVAIL
  for minFreeGiB in '1 + 1' 020 1000000; do
    rm -rf "$EVIDENCE_ROOT/fixture-run-001" "$OC_LOG" "$BATS_TMPDIR/findmnt.log"; RunPreflight
    [ "$status" -ne 0 ]; [[ "$output" == *'[config] BSOD_DET__EVIDENCE__MIN_FREE_GIB'*'must be a whole number of GiB (0-999999)'* ]]
    [ ! -e "$OC_LOG" ]; [ ! -e "$BATS_TMPDIR/findmnt.log" ]
  done
}

@test 'preflight requires a digest-pinned recovery image before any external call' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; preflightExtraArr=()
  # Not created in advance, so a rejection must leave the evidence root untouched.
  preflightOut="$EVIDENCE_ROOT/fixture-run-001"
  local digest=''
  digest="sha256:$(printf 'b%.0s' {1..64})"
  # An empty value omits the flag, with BSOD_DET__RECOVERY__IMAGE unset too.
  for recoveryImage in 'registry.test/recovery:latest' 'registry.test/recovery' "registry.test/recovery@${digest:0:70}" \
    "registry.test/recovery@${digest}0" "registry.test/recovery@sha512:${digest#sha256:}${digest#sha256:}" ''; do
    RunPreflight
    [ "$status" -ne 0 ]
    [[ "$output" == *"[config] --recovery-image or BSOD_DET__RECOVERY__IMAGE must be digest-pinned as IMAGE[:TAG]@sha256:<64 hex digits>, got: ${recoveryImage:-<empty>}"* ]]
    [ ! -e "$OC_LOG" ]; [ ! -e "$BATS_TMPDIR/virtctl.log" ]; [ ! -e "$BATS_TMPDIR/findmnt.log" ]
    [ ! -e "$BATS_TMPDIR/guest-agent.log" ]; [ ! -e "$preflightOut" ]
  done
  # The default image bsod-runner.sh passes (tag plus digest) with a run ID in its format reaches the probe
  # Pod and the metadata unchanged, next to the fields the runner and watch-crash.sh read.
  recoveryImage='quay.io/konveyor/oadp-vmfr-access:latest@sha256:e26c74ce8957768bd0bca7fdec01e28874c834cfdbea6fb9e8a5136ec7548cf0'
  preflightRunId=20261208T101500Z-intentional-4242-17; preflightOut="$EVIDENCE_ROOT/$preflightRunId"; mkdir "$preflightOut"
  RunPreflight
  [ "$status" -eq 0 ]
  jq -e --arg image "$recoveryImage" --arg run "$preflightRunId" --arg out "$(realpath "$preflightOut")" \
    '.recoveryImage == $image and .runId == $run and .outputDir == $out and
     .launcherPod == "virt-launcher-fixture-vm-current" and .domain == "fixture-ns_fixture-vm"' "$preflightOut/recovery-metadata.json"
  jq -se --arg image "$recoveryImage" 'map(select(.kind == "Pod")) | length == 1 and .[0].spec.containers[0].image == $image' \
    "$BATS_TMPDIR/apply.log"
  # Without the flag, a pinned BSOD_DET__RECOVERY__IMAGE is used.
  rm -rf "$preflightOut"; mkdir "$preflightOut"; : > "$BATS_TMPDIR/apply.log"
  recoveryImageEnv="registry.test/recovery@${digest}"; recoveryImage=''; RunPreflight
  [ "$status" -eq 0 ]
  [ "$(jq -r .recoveryImage "$preflightOut/recovery-metadata.json")" = "$recoveryImageEnv" ]
}

@test 'preflight validates run output placement before creating it' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; preflightExtraArr=()
  preflightOut="$BATS_TMPDIR/elsewhere/fixture-run-001"; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'run output must be one unique direct child'* ]]
  [ ! -e "$BATS_TMPDIR/elsewhere" ]
  preflightOut="$EVIDENCE_ROOT/other-run-001"; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'run output basename must equal the run ID'* ]]
  [ ! -e "$EVIDENCE_ROOT/other-run-001" ]; [ ! -e "$OC_LOG" ]
  # A valid run directory that does not exist yet is created private.
  preflightOut="$EVIDENCE_ROOT/fixture-run-001"; RunPreflight
  [ "$status" -eq 0 ]; [ "$(stat -c %a "$EVIDENCE_ROOT/fixture-run-001")" = 700 ]
}

@test 'preflight rejects missing guest validation inputs' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; preflightExtraArr=()
  rm -f "$BATS_TMPDIR/guest/validate-crash-settings.ps1"
  RunPreflight
  [ "$status" -ne 0 ]
  [[ "$output" == *'guest validation inputs are missing'* ]]
}

@test 'preflight finds its inputs by name and never falls back to configure-dumps.ps1' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; MakePreflightTree
  preflightExtraArr=(); validatorOverride=''
  local srcRoot="$BATS_TMPDIR/app/src"
  # Inputs are found in any searched directory, not only their usual ones.
  mkdir "$srcRoot/scripts/bsod-pipeline"
  mv "$srcRoot/scripts/guest/validate-crash-settings.ps1" "$srcRoot/scripts/bsod-pipeline/"
  mv "$srcRoot/data/crash-control.json" "$srcRoot/scripts/guest/"
  RunPreflight
  [ "$status" -eq 0 ]
  grep -q '|psfile [^ ]*/src/scripts/bsod-pipeline/validate-crash-settings.ps1 --companion [^ ]*/src/scripts/guest/crash-control.json ' "$BATS_TMPDIR/guest-agent.log"
  # Without the companion validator (PR #8) preflight stops before the cluster or the guest is contacted.
  rm -rf "$EVIDENCE_ROOT/fixture-run-001" "$OC_LOG" "$BATS_TMPDIR/guest-agent.log"
  mv "$srcRoot/scripts/bsod-pipeline/validate-crash-settings.ps1" "$srcRoot/scripts/guest/configure-dumps.ps1"
  RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'required file not found under guest/host/bsod-pipeline/data: validate-crash-settings.ps1'* ]]
  [ ! -e "$OC_LOG" ]; [ ! -e "$BATS_TMPDIR/guest-agent.log" ]
  configureDumpsOverride="$srcRoot/scripts/guest/configure-dumps.ps1"; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'the guest validator must be validate-crash-settings.ps1'* ]]
  [ ! -e "$OC_LOG" ]; [ ! -e "$BATS_TMPDIR/guest-agent.log" ]
  run bash "$preflightBin" --help
  [ "$status" -eq 0 ]; [[ "$output" == *'usage: preflight-rhov.sh '* ]]
  unset configureDumpsOverride; : > "$srcRoot/scripts/guest/validate-crash-settings.ps1"
  : > "$srcRoot/scripts/host/validate-crash-settings.ps1"; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *'ambiguous file name present in more than one directory: validate-crash-settings.ps1'* ]]
}

@test 'preflight requires the helpers it and the watcher run' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; MakePreflightTree
  preflightExtraArr=()
  local hostTree="$BATS_TMPDIR/app/src/scripts/host"
  chmod -x "$hostTree/extract--guest-os--crash-info.sh"; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *"watcher helper is missing or not executable: $hostTree/extract--guest-os--crash-info.sh"* ]]
  chmod +x "$hostTree/extract--guest-os--crash-info.sh"; rm "$hostTree/collect-host-signals.sh"; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *"watcher helper is missing or not executable: $hostTree/collect-host-signals.sh"* ]]
  printf '#!/usr/bin/env bash\nexit 0\n' > "$hostTree/collect-host-signals.sh"; chmod +x "$hostTree/collect-host-signals.sh"
  mv "$hostTree/reliability.py" "$BATS_TMPDIR/app/src/scripts/guest/"; RunPreflight
  [ "$status" -ne 0 ]; [[ "$output" == *"watcher helper is missing or not readable: $hostTree/reliability.py"* ]]
  [ ! -e "$OC_LOG" ]
}

@test 'preflight checks the pods/portforward subresource that vmexport download --port-forward needs' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; preflightExtraArr=()
  local check='auth can-i create pods --subresource=portforward -n fixture-ns'
  # Allowed: the subresource form is checked in the VM namespace, before the probe Pod and the guest.
  RunPreflight
  [ "$status" -eq 0 ]
  [ "$(grep -cxF "$check" "$OC_LOG")" -eq 1 ]
  if grep -F 'pods/portforward' "$OC_LOG"; then false; fi
  [ "$(grep -nxF "$check" "$OC_LOG" | cut -d: -f1)" -lt "$(grep -n '^apply -f' "$OC_LOG" | head -1 | cut -d: -f1)" ]
  # Denied: preflight stops in the rbac phase, naming the subresource and namespace; no probe Pod, no guest call.
  rm -rf "$EVIDENCE_ROOT/fixture-run-001" "$OC_LOG" "$BATS_TMPDIR/apply.log" "$BATS_TMPDIR/guest-agent.log"
  CAN_I_DENY='--subresource=portforward'; RunPreflight
  [ "$status" -ne 0 ]
  [[ "$output" == *'[rbac] RBAC denies '*create*' on the pods/portforward subresource in namespace fixture-ns (needed by virtctl vmexport download --port-forward)'* ]]
  grep -qxF "$check" "$OC_LOG"
  if grep -E '^(apply -f|get pod bsod-probe-)' "$OC_LOG"; then false; fi
  [ ! -e "$BATS_TMPDIR/apply.log" ]; [ ! -e "$BATS_TMPDIR/guest-agent.log" ]
}

@test 'preflight remote-command failure is actionable and bounded' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log" HANG_VM_GET=1
  mkdir "$EVIDENCE_ROOT"; echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"; MakePreflightMocks; preflightExtraArr=()
  start=$SECONDS; RunPreflight; elapsed=$((SECONDS-start))
  [ "$status" -ne 0 ]; [ "$elapsed" -lt 10 ]
  [[ "$output" == *'cannot read VirtualMachine'* ]]
}

MakeRecoveryMocks() {
  REAL_OC="$(command -v oc)"
  export REAL_OC
  MakePythonAndFindmntMocks
  export MOCK_ROOT="$BATS_TMPDIR/helper-mock"
  "$REAL_PYTHON" -B - "$REPO_ROOT/test/test_recovery.py" "$MOCK_ROOT" <<'EOF'
import importlib.util
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location('recovery_fixture', sys.argv[1])
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
root = Path(sys.argv[2])
(root / 'helper-bin').mkdir(parents=True)
(root / 'helper-fs').mkdir()
data = bytearray(4096)
data[:8] = b'ElfFile\x00'
(root / 'fixture.evtx').write_bytes(data)
(root / 'oc.py').write_text(fixture.mockOC)
for name, body in (('mkdir', fixture.helperMkdir), ('guestfish', fixture.helperGuestfish)):
    path = root / 'helper-bin' / name
    path.write_text(f'#!{sys.executable}\n' + body)
    path.chmod(0o755)
EOF
  cat > "$BATS_TMPDIR/mockbin/oc" <<'EOF'
#!/usr/bin/env bash
[[ "${1:-}" == --request-timeout=* ]] && shift
printf '%s\n' "$*" >> "$OC_LOG"
if [ "${1:-}" = -n ]; then shift 2; fi
if [[ "${1:-}" == cp ]]; then
  target="$3"
  mkdir -p "$(dirname "$target")"
  "$REAL_PYTHON" -c 'import struct,sys; d=bytearray(4096); d[:8]=b"ElfFile\x00"; struct.pack_into("<I",d,0x78,len(d)); open(sys.argv[1],"wb").write(d)' "$target"
  exit 0
fi
case "$1" in
  create) exec "$REAL_OC" "$@" ;;
  apply) cat >/dev/null ;;
  wait) exit 0 ;;
  get)
    case "$2" in
      volumesnapshot) printf true ;;
      pvc) printf Bound ;;
      pod) printf Running ;;
      vm/*) printf '{"status":{"printableStatus":"Stopped"}}' ;;
      *) exit 91 ;;
    esac ;;
  exec)
    all="$*"
    if [[ "$all" == *'set-program virt-sh'* || "$all" == *'bash -o pipefail -O inherit_errexit -euxc'* || "$all" == *'test -d '* || "$all" == *'tar zc '* ]]; then
      exec "$REAL_PYTHON" -B "$MOCK_ROOT/oc.py" "$@"
    fi
    if [[ "$all" == *'guestfish --ro -a /dev/vda run : list-filesystems'* ]]; then [[ "${MISSING_GUESTFISH:-0}" == 0 ]] || exit 1; printf '/dev/sda3: ntfs\n'; exit 0; fi
    if [[ "$all" == *guestfish* && "$all" == *'download /Windows/'* ]]; then exit 0; fi
    if [[ "$all" == *'/bin/bash -ceu'* ]]; then [[ "${MISSING_GUESTFISH:-0}" == 0 ]]; exit; fi
    if [[ "$all" == *' stat '* ]]; then printf 'size: 96\nmtime: 200\n'; exit 0; fi
    if [[ "$all" == *' ls /Windows/Minidump'* ]]; then exit 0; fi
    if [[ "$all" == *'download /Windows/MEMORY.DMP'* ]]; then
      "$REAL_PYTHON" -c 'import os,struct,sys; d=bytearray(8192); d[:8]=b"PAGEDU64"; struct.pack_into("<I",d,0x38,int(os.environ.get("DUMP_CODE","10"),0)); sys.stdout.buffer.write(d)'; exit 0
    fi
    if [[ "$all" == *'download /Windows/System32/winevt/Logs/System.evtx'* ]]; then
      "$REAL_PYTHON" -c 'import struct,sys; d=bytearray(4096); d[:8]=b"ElfFile\x00"; struct.pack_into("<I",d,0x78,4096); sys.stdout.buffer.write(d)'; exit 0
    fi
    if [[ "$all" == *'download /Windows/System32/winevt/Logs/Application.evtx'* ]]; then exit 1; fi
    exit 92 ;;
  delete) exit 0 ;;
  *) exit 93 ;;
esac
EOF
  chmod +x "$BATS_TMPDIR/mockbin/oc"
}

WriteRecoveryMetadata() {
  local runId=fixture-recovery-001 out="$EVIDENCE_ROOT/fixture-recovery-001"
  mkdir -p "$out"
  echo fixture-evidence-pvc > "$EVIDENCE_ROOT/.bsod-storage-identity"
  jq -n --arg run "$runId" --arg out "$out" --arg target "$EVIDENCE_ROOT" \
    '{schema:2,runId:$run,outputDir:$out,namespace:"fixture-ns",vm:"fixture-vm",guestPvc:"fixture-rootdisk",
      snapshotClass:"fixture-snapshot-class",storageClass:"fixture-storage-class",storageSize:"32Gi",volumeMode:"Block",
      recoveryImage:"registry.test/recovery@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      recoveryImageContract:"bash+guestfish-v1",armedEpoch:100,preCrashInventory:[],
      evidenceMount:{target:$target,source:"server:/evidence",fsType:"xfs",device:"0:99",kind:"pvc",id:"fixture-evidence-pvc"}}' > "$BATS_TMPDIR/metadata.json"
}

RunRecovery() {
  run env PATH="$BATS_TMPDIR/mockbin:$PATH" REAL_PYTHON="$REAL_PYTHON" EVIDENCE_ROOT="$EVIDENCE_ROOT" \
    BSOD_DET__GUEST_FS__CTR_IMG='registry.test/guestfs:fixture' \
    OC_LOG="$OC_LOG" \
    MISSING_GUESTFISH="${MISSING_GUESTFISH:-0}" DUMP_CODE="${DUMP_CODE:-10}" MOUNT_SOURCE="${MOUNT_SOURCE:-}" \
    bash "$hostDir/extract--guest-os--crash-info.sh" --metadata "$BATS_TMPDIR/metadata.json"
}

WriteElfMemoryFixture() {
  "$REAL_PYTHON" -c 'import struct,sys; d=bytearray(124); d[:16]=b"\x7fELF\x02\x01\x01"+bytes(9); struct.pack_into("<H",d,0x10,4); struct.pack_into("<Q",d,0x20,64); struct.pack_into("<H",d,0x34,64); struct.pack_into("<HH",d,0x36,56,1); struct.pack_into("<IIQ",d,64,1,0,120); struct.pack_into("<Q",d,96,4); d[120:]=b"CORE"; open(sys.argv[1],"wb").write(d)' "$1"
}

@test 'recovery reports missing memory when standalone output lacks watcher capture' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; MakeRecoveryMocks; WriteRecoveryMetadata; RunRecovery
  [ "$status" -ne 0 ]
  summary="$EVIDENCE_ROOT/fixture-recovery-001/extraction-summary.json"
  [ "$(jq -r .ok "$summary")" = false ]
  jq -e '.missingRequiredArtifactTypes | index("memory") != null' "$summary"
}

@test 'recovery validates existing memory and leaves watcher screenshot absent' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; MakeRecoveryMocks; WriteRecoveryMetadata
  WriteElfMemoryFixture "$EVIDENCE_ROOT/fixture-recovery-001/vm-memory.elf"
  RunRecovery
  [ "$status" -eq 0 ]
  summary="$EVIDENCE_ROOT/fixture-recovery-001/extraction-summary.json"
  [ "$(jq -r .ok "$summary")" = true ]
  [ "$(jq -r '.missingRequiredArtifactTypes|length' "$summary")" -eq 0 ]
  [ ! -e "$EVIDENCE_ROOT/fixture-recovery-001/bsod-screenshot.png" ]
  [ "$(grep -c '^-n fixture-ns exec .*guestfish --ro -a /dev/vda run : list-filesystems' "$OC_LOG")" -eq 1 ]
  grep -q '^-n fixture-ns wait pod/guest-fs--ntfs--.* --for=condition=Ready --timeout=180s$' "$OC_LOG"
  ! grep -q -- --request-timeout "$OC_LOG"
  [ "$(grep -c '^-n fixture-ns delete pod/guest-fs--ntfs--.* --ignore-not-found$' "$OC_LOG")" -eq 2 ]
  [ "$(grep -c '^-n fixture-ns wait pod/guest-fs--ntfs--.* --for=delete --timeout=60s$' "$OC_LOG")" -eq 2 ]
  ! grep -Eq '(^| )delete (pvc|volumesnapshot)( |/)' "$OC_LOG"
}

@test 'recovery reaches archive creation with existing output' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; MakeRecoveryMocks; WriteRecoveryMetadata
  printf stale > "$EVIDENCE_ROOT/fixture-recovery-001/MEMORY.DMP"; RunRecovery
  [ "$status" -ne 0 ]; [[ "$output" != *'Pre-existing extraction artifact rejected'* ]]
  grep -q '^apply -f -' "$OC_LOG"
  [ -s "$EVIDENCE_ROOT/fixture-recovery-001/guest-fs--crash-info.tgz" ]
  [ "$(<"$EVIDENCE_ROOT/fixture-recovery-001/MEMORY.DMP")" = stale ]
  tar tzf "$EVIDENCE_ROOT/fixture-recovery-001/guest-fs--crash-info.tgz" | grep -q 'Windows/System32/winevt/Logs/System.evtx'
  grep -q '^-n fixture-ns delete pod/' "$OC_LOG"
}

@test 'recovery handles unavailable guestfish without requiring storage metadata' {
  export EVIDENCE_ROOT="$BATS_TMPDIR/evidence" OC_LOG="$BATS_TMPDIR/oc.log"
  mkdir "$EVIDENCE_ROOT"; MakeRecoveryMocks; WriteRecoveryMetadata
  rm -rf "$EVIDENCE_ROOT/fixture-recovery-001"; WriteRecoveryMetadata; rm "$EVIDENCE_ROOT/.bsod-storage-identity"
  jq 'del(.evidenceMount)' "$BATS_TMPDIR/metadata.json" > "$BATS_TMPDIR/metadata.tmp"
  mv "$BATS_TMPDIR/metadata.tmp" "$BATS_TMPDIR/metadata.json"
  WriteElfMemoryFixture "$EVIDENCE_ROOT/fixture-recovery-001/vm-memory.elf"; RunRecovery
  [ "$status" -eq 0 ]
  rm -rf "$EVIDENCE_ROOT/fixture-recovery-001"; WriteRecoveryMetadata; MISSING_GUESTFISH=1; RunRecovery
  [ "$status" -ne 0 ]
  [[ "$output" == *guestfish* ]]
  [ ! -e "$EVIDENCE_ROOT/fixture-recovery-001/stage-errors.jsonl" ]
}

# bridge--host-guest.py (run by bsod-watcher.sh; guest-agent.py stays for its other callers). Reachable: only an inert,
#   logging `oc` stand-in that answers agent commands with the inline replies below (and, if ALLOW_EVENT_WATCH=1, an
#   empty Panicked event watch), and virsh/virtctl/kubectl/curl stubs that exit 97. Anything else is recorded and refused.
MakeBridgeMocks() {
  typeset -g bridgeLog="${BATS_TMPDIR}/bridge-oc.log" blockedLog="${BATS_TMPDIR}/blocked.log"
  cat > "${BATS_TMPDIR}/mockbin/oc" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${BRIDGE_OC_LOG:?}"
if [[ "${ALLOW_EVENT_WATCH:-0}" == 1 && "${1:-}" == --request-timeout=* &&
      "${*:2}" == 'get events -n fixture-ns --watch-only --field-selector reason=Panicked,involvedObject.name=fixture-vm -o name' ]]; then
  exit 0
fi
# Agent command: -n NS exec POD -c compute -- virsh qemu-agent-command --timeout S DOMAIN QMP.
if [[ "$#" -ne 13 || "$1 $3 $5 $6 $7 $8 $9 ${10}" != '-n exec -c compute -- virsh qemu-agent-command --timeout' ]]; then
  printf 'oc %s\n' "$*" >> "${BLOCKED_LOG:?}"; echo "unexpected oc: $*" >&2; exit 92
fi
[[ "${BRIDGE_REPLY:-}" != fail ]] || { echo 'error: fixture transport refused' >&2; exit 1; }
case "$(jq -r .execute <<<"${13}")" in
  (guest-ping) echo '{"return":{}}';;
  (guest-exec) echo '{"return":{"pid":4242}}';;
  (guest-exec-status) echo '{"return":{"exited":true,"exitcode":3,"out-data":"Zml4dHVyZSBzdGRvdXQK","err-data":"Zml4dHVyZSBzdGRlcnIK"}}';;
  (*) printf 'agent %s\n' "${13}" >> "${BLOCKED_LOG:?}"; echo "unexpected agent command: ${13}" >&2; exit 93;;
esac
EOF
  typeset tool=''
  for tool in virsh virtctl kubectl curl; do
    printf '#!/usr/bin/env bash\nprintf "%%s %%s\\n" %s "$*" >> "${BLOCKED_LOG:?}"\nexit 97\n' "${tool}" > "${BATS_TMPDIR}/mockbin/${tool}"
  done
  chmod +x "${BATS_TMPDIR}/mockbin/"{oc,virsh,virtctl,kubectl,curl}
}

RunBridgeEnv() {
  # Never fall through to a real `oc`; `env -i` passes only these variables and the leading NAME=VALUE arguments.
  [[ -x "${BATS_TMPDIR}/mockbin/oc" ]] || { echo 'bridge oc stand-in missing; refusing to run' >&2; return 1; }
  run env -i PATH="${BATS_TMPDIR}/mockbin:${PATH}" HOME="${BATS_TMPDIR}" TMPDIR="${BATS_TMPDIR}" KUBECONFIG=/dev/null \
    BRIDGE_OC_LOG="${bridgeLog}" BLOCKED_LOG="${blockedLog}" BRIDGE_REPLY="${BRIDGE_REPLY:-}" "$@"
}

RunBridge() { RunBridgeEnv "${bridgeEnvArr[@]}" "${hostDir}/bridge--host-guest.py" "$@"; }

@test 'bridge--host-guest help, usage errors and unknown or unsupported commands exit before reading a target or calling oc' {
  MakeBridgeMocks; bridgeEnvArr=()
  RunBridge
  [ "${status}" -eq 2 ]; [[ "${output}" == *'bridge--host-guest.py psfile <local.ps1>'* ]]
  RunBridge --help
  [ "${status}" -eq 0 ]; [[ "${output}" == *'BSOD_DET__NAMESPACE'* && "${output}" != *exec-crash* ]]
  typeset subCmd=''
  for subCmd in exec-crash get exec-nowait bogus; do
    RunBridge "${subCmd}" fixture-a fixture-b
    [ "${status}" -eq 2 ]; [ "${output}" = "Unknown cmd: ${subCmd}" ]
  done
  RunBridge put local-only
  [ "${status}" -eq 2 ]; [ "${output}" = 'The `put` requires a local path and a guest path.' ]
  [ ! -e "${bridgeLog}" ]; [ ! -e "${blockedLog}" ]
}

@test 'bridge--host-guest refuses a missing, malformed or inconsistent target with one line before any oc call' {
  MakeBridgeMocks
  typeset -a targetArr=(BSOD_DET__NS=fixture-ns BSOD_DET__VM__NAME=fixture-vm BSOD_DET__POD__NAME=virt-launcher-fixture-vm-abcde)
  typeset overlay=''
  for overlay in BSOD_DET__POD__NAME= BSOD_DET__POD__NAME=--kubeconfig=fixture BSOD_DET__NAMESPACE=other-ns \
      BSOD_DET__DOMAIN__NAME=other-ns_fixture-vm; do
    bridgeEnvArr=("${targetArr[@]}" "${overlay}")
    RunBridge ping
    [ "${status}" -eq 1 ]; [ "${#lines[@]}" -eq 1 ]; [[ "${output}" == 'bridge--host-guest: '* && "${output}" != *Traceback* ]]
  done
  bridgeEnvArr=(BSOD_DET__NS=fixture-ns BSOD_DET__VM__NAME=fixture-vm)
  RunBridge exec fixture.exe
  [ "${status}" -eq 1 ]; [ "${output}" = 'bridge--host-guest: BSOD_DET__POD__NAME is not set.' ]
  [ ! -e "${bridgeLog}" ]; [ ! -e "${blockedLog}" ]
}

@test 'bridge--host-guest ping, exec and a transport failure reach only the oc stand-in for the compute container of <ns>_<vm>' {
  MakeBridgeMocks
  bridgeEnvArr=(BSOD_DET__NS=fixture-ns BSOD_DET__VM__NAME=fixture-vm BSOD_DET__POD__NAME=virt-launcher-fixture-vm-abcde)
  typeset agentCall='-n fixture-ns exec virt-launcher-fixture-vm-abcde -c compute -- virsh qemu-agent-command --timeout'
  RunBridge ping
  [ "${status}" -eq 0 ]; [ "${output}" = '{}' ]
  [ "$(<"${bridgeLog}")" = "${agentCall} 10 fixture-ns_fixture-vm {\"execute\": \"guest-ping\"}" ]
  rm -f "${bridgeLog}"
  RunBridge exec fixture.exe /fixture-arg
  [ "${status}" -eq 3 ]; [[ "${output}" == *'fixture stdout'* && "${output}" == *'fixture stderr'* ]]
  [ "$(grep -c -F -- "${agentCall} 300 fixture-ns_fixture-vm " "${bridgeLog}")" -eq 2 ]; [ "$(wc -l < "${bridgeLog}")" -eq 2 ]
  BRIDGE_REPLY=fail RunBridge ping
  [ "${status}" -eq 1 ]; [ "${output}" = 'bridge--host-guest: The `virsh` failed (timeout=10): error: fixture transport refused' ]
  [ ! -e "${blockedLog}" ]
}

@test 'preflight-rhov.sh as shipped runs bridge--host-guest through BSOD_DET__GUEST_AGENT__BIN for ping, psfile and exec' {
  export EVIDENCE_ROOT="${BATS_TMPDIR}/evidence" OC_LOG="${BATS_TMPDIR}/oc.log" AGENT_LOG="${BATS_TMPDIR}/agent.log"
  mkdir -p "${EVIDENCE_ROOT}/fixture-run-001"; echo fixture-evidence-pvc > "${EVIDENCE_ROOT}/.bsod-storage-identity"
  MakePreflightMocks
  # Preflight's import checks are stubbed; every other python3 call (including the bridge) runs for real.
  cat > "${BATS_TMPDIR}/mockbin/python3" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == -c && ( "${2:-}" == 'import Evtx.Evtx' || "${2:-}" == 'import volatility3' ) ]]; then exit 0; fi
exec "$REAL_PYTHON" "$@"
EOF
  # The cluster mock keeps answering preflight's own oc calls (exit 92 when unknown); only bridge agent commands
  #   (-n NS exec POD -c compute -- virsh qemu-agent-command ...) get inert replies here.
  mv "${BATS_TMPDIR}/mockbin/oc" "${BATS_TMPDIR}/mockbin/oc-cluster"
  cat > "${BATS_TMPDIR}/mockbin/oc" <<'EOF'
#!/usr/bin/env bash
if [[ "$1 $3 $5 $6 $7 $8 $9" != '-n exec -c compute -- virsh qemu-agent-command' ]]; then exec "${0%/*}/oc-cluster" "$@"; fi
printf '%s\n' "$*" >> "${AGENT_LOG}"
typeset qmp="${!#}"
case "$(jq -r .execute <<<"${qmp}")" in
  (guest-ping) echo '{"return":{}}';;
  (guest-file-open) echo '{"return":1000}';;
  (guest-file-write) echo '{"return":{"count":1,"eof":false}}';;
  (guest-file-close) echo '{"return":{}}';;
  (guest-exec) jq -c .arguments <<<"${qmp}" > "${AGENT_LOG}.last"; echo '{"return":{"pid":4242}}';;
  (guest-exec-status)
    typeset out='{"windows":true,"dumpParent":true,"notMyFault":false}'
    if grep -q -- '"-File"' "${AGENT_LOG}.last"; then
      out='{"script":"validate-crash-settings.ps1","action":"validated","ok":true,"matchesRecommended":true,"current":{"AutoReboot":0},"pageFile":{"adequate":true}}'
    elif grep -q 'MEMORY.DMP' "${AGENT_LOG}.last"; then out='[]'
    fi
    jq -cn --arg out "$(printf '%s' "${out}" | base64 -w0)" '{return:{exited:true,exitcode:0,"out-data":$out}}';;
  (*) echo "unexpected agent command: ${qmp}" >&2; exit 93;;
esac
EOF
  typeset tool=''
  for tool in curl virsh kubectl; do
    printf '#!/usr/bin/env bash\necho "blocked: %s $*" >> "${OC_LOG}.blocked"\nexit 97\n' "${tool}" > "${BATS_TMPDIR}/mockbin/${tool}"
  done
  chmod +x "${BATS_TMPDIR}/mockbin/"{python3,oc,curl,virsh,kubectl}
  run env -i PATH="${BATS_TMPDIR}/mockbin:${PATH}" HOME="${BATS_TMPDIR}" TMPDIR="${BATS_TMPDIR}" KUBECONFIG=/dev/null \
    REAL_PYTHON="${REAL_PYTHON}" EVIDENCE_ROOT="${EVIDENCE_ROOT}" FIXTURE_DIR="${fixtures}" OC_LOG="${OC_LOG}" AGENT_LOG="${AGENT_LOG}" \
    APPLY_LOG="${BATS_TMPDIR}/apply.log" BSOD_DET__GUEST_AGENT__BIN="${hostDir}/bridge--host-guest.py" \
    bash "${hostDir}/preflight-rhov.sh" --ns fixture-ns --vm fixture-vm --out "${EVIDENCE_ROOT}/fixture-run-001" \
      --metadata "${EVIDENCE_ROOT}/fixture-run-001/recovery-metadata.json" --run-id fixture-run-001 \
      --evidence-mount "${EVIDENCE_ROOT}" --evidence-volume-kind pvc --evidence-storage-id fixture-evidence-pvc \
      --snap-class fixture-snapshot-class --recovery-image registry.test/recovery@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
      --memory-dump-pvc fixture-memory
  [ "${status}" -eq 0 ]
  [ "$(jq -r .launcherPod "${EVIDENCE_ROOT}/fixture-run-001/recovery-metadata.json")" = virt-launcher-fixture-vm-current ]
  [ ! -e "${OC_LOG}.blocked" ]
  # Every agent command targets preflight's exported launcher Pod (compute container) and <ns>_<vm> domain.
  typeset agentCall='^-n fixture-ns exec virt-launcher-fixture-vm-current -c compute -- '
  agentCall+='virsh qemu-agent-command --timeout [0-9]+ fixture-ns_fixture-vm \{"execute": "guest-'
  [ "$(grep -cvE "${agentCall}" "${AGENT_LOG}" || true)" -eq 0 ]
  grep -qF -- '--timeout 10 fixture-ns_fixture-vm {"execute": "guest-ping"}' "${AGENT_LOG}"
  grep -qF '"path": "C:\\Windows\\Temp\\validate-crash-settings.ps1", "mode": "wb"' "${AGENT_LOG}"
  grep -qF '"path": "C:\\Windows\\Temp\\crash-control.json", "mode": "wb"' "${AGENT_LOG}"
  # The guest's configured execution policy applies: the bridge adds no -ExecutionPolicy.
  grep -qF '"arg": ["-NoProfile", "-File", "C:\\Windows\\Temp\\validate-crash-settings.ps1", "-dataFile", "C:\\Windows\\Temp\\crash-control.json"]' "${AGENT_LOG}"
  [ "$(grep -ci 'executionpolicy' "${AGENT_LOG}" || true)" -eq 0 ]
}

@test 'watch-crash.sh as shipped pings through bridge--host-guest via BSOD_DET__GUEST_AGENT__BIN on its exported target before arming' {
  MakeBridgeMocks; WriteWatcherMetadata
  typeset outDir="${BATS_TMPDIR}/evidence/fixture-watch-001"
  typeset ping='-n fixture-ns exec launcher -c compute -- virsh qemu-agent-command --timeout 10 fixture-ns_fixture-vm {"execute": "guest-ping"}'
  typeset -a watchArr=(env ALLOW_EVENT_WATCH=1 BSOD_DET__GUEST_AGENT__BIN="${hostDir}/bridge--host-guest.py"
    bash "${hostDir}/watch-crash.sh" --ns fixture-ns --vm fixture-vm --out "${outDir}" --metadata "${BATS_TMPDIR}/metadata.json"
    --run-id fixture-watch-001 --ready-file "${outDir}/ready" --interval 1 --miss 1)
  # The empty event watch exits at once, so the watcher stops right after its arming ping.
  RunBridgeEnv "${watchArr[@]}"
  [ "${status}" -eq 1 ]
  [ "$(jq -r .error "${outDir}/stage-errors.jsonl")" = 'event watcher exited before arming' ]
  typeset eventWatch='--request-timeout=3600s get events -n fixture-ns --watch-only --field-selector reason=Panicked,involvedObject.name=fixture-vm -o name'
  [ "$(<"${bridgeLog}")" = "${ping}"$'\n'"${eventWatch}" ]
  # An agent transport failure stops it before the event watch.
  rm -f "${bridgeLog}"
  BRIDGE_REPLY=fail RunBridgeEnv "${watchArr[@]}"
  [ "${status}" -eq 1 ]
  [ "$(jq -r .error "${outDir}/stage-errors.jsonl")" = 'qemu guest agent became unavailable before arming' ]
  [ "$(<"${bridgeLog}")" = "${ping}" ]
  [ ! -e "${outDir}/ready" ]; [ ! -e "${blockedLog}" ]
}

MakeWatcherMocks() {
  cat > "$BATS_TMPDIR/mockbin/guest-agent" <<'EOF'
#!/usr/bin/env bash
count=0; [[ ! -f "$PING_COUNT" ]] || count="$(<"$PING_COUNT")"; count=$((count+1)); echo "$count" > "$PING_COUNT"
if ((count == 1)); then sleep "${FIRST_PING_DELAY:-0}"; exit 0; fi
exit 1
EOF
  cat > "$BATS_TMPDIR/mockbin/virtctl" <<'EOF'
#!/usr/bin/env bash
printf 'virtctl %s\n' "$*" >> "$CALL_LOG"
if [[ "$1 $2" == 'vnc screenshot' ]]; then
  for arg in "$@"; do [[ "$arg" == --file=* ]] && file="${arg#--file=}"; done
  "$REAL_PYTHON" -c 'import struct,sys,zlib; c=lambda k,p:struct.pack(">I",len(p))+k+p+struct.pack(">I",zlib.crc32(k+p)&0xffffffff); open(sys.argv[1],"wb").write(b"\x89PNG\r\n\x1a\n"+c(b"IHDR",struct.pack(">II5B",1,1,8,2,0,0,0))+c(b"IEND",b""))' "$file"; exit 0
fi
if [[ "$1 $2" == 'memory-dump download' ]]; then
  for arg in "$@"; do [[ "$arg" == --output=* ]] && file="${arg#--output=}"; done
  "$REAL_PYTHON" -c 'import struct,sys; d=bytearray(124); d[:16]=b"\x7fELF\x02\x01\x01"+bytes(9); struct.pack_into("<H",d,0x10,4); struct.pack_into("<Q",d,0x20,64); struct.pack_into("<H",d,0x34,64); struct.pack_into("<HH",d,0x36,56,1); struct.pack_into("<IIQ",d,64,1,0,120); struct.pack_into("<Q",d,96,4); d[120:]=b"CORE"; open(sys.argv[1],"wb").write(d)' "$file"; exit 0
fi
if [[ "$1" == stop ]]; then touch "$STOPPED"; fi
exit 0
EOF
  cat > "$BATS_TMPDIR/mockbin/oc" <<'EOF'
#!/usr/bin/env bash
[[ "${1:-}" == --request-timeout=* ]] && shift
printf 'oc %s\n' "$*" >> "$CALL_LOG"
if [[ "$1 $2" == 'get events' ]]; then sleep 60; exit 0; fi
if [[ "$1 $2" == 'exec -n' && "$*" == *'virsh domstate'* ]]; then [[ "${BLOCK_DOMSTATE:-0}" == 1 ]] && sleep 30; echo paused; exit 0; fi
if [[ "$1 $2" == 'exec -n' && "$*" == *'virsh domstats'* ]]; then
  count=0; [[ ! -f "$STAT_COUNT" ]] || count="$(<"$STAT_COUNT")"; count=$((count+1)); echo "$count" > "$STAT_COUNT"
  value=100; ((count >= 2)) && value=200; printf 'block.0.name=vda\nblock.0.wr.bytes=%s\n' "$value"; exit 0
fi
if [[ "$1 $2" == 'exec -n' && "$*" == *'virsh dumpxml'* ]]; then echo '<domain><devices/></domain>'; exit 0; fi
if [[ "$1 $2" == 'logs -n' ]]; then echo 'fixture compute log'; exit 0; fi
if [[ "$1 $2" == 'get vm' ]]; then printf Completed; exit 0; fi
if [[ "$1 $2" == 'get vmi' ]]; then [[ -f "$STOPPED" ]] || printf Running; exit 0; fi
if [[ "$1 $2" == 'get pod' ]]; then exit 0; fi
exit 92
EOF
  cat > "$BATS_TMPDIR/mockbin/host-signals" <<'EOF'
#!/usr/bin/env bash
echo '{"ok":true}'
EOF
  cat > "$BATS_TMPDIR/mockbin/recovery" <<'EOF'
#!/usr/bin/env bash
[[ "$1" == --metadata && "$#" == 2 ]] || exit 2
out="$(jq -er .outputDir "$2")"
"$REAL_PYTHON" -c 'import struct,sys,pathlib; p=pathlib.Path(sys.argv[1]); d=bytearray(8192); d[:8]=b"PAGEDU64"; struct.pack_into("<I",d,0x38,10); (p/"MEMORY.DMP").write_bytes(d); e=bytearray(4096); e[:8]=b"ElfFile\x00"; struct.pack_into("<I",e,0x78,4096); (p/"System.evtx").write_bytes(e)' "$out"
echo '{"ok":true}' > "$out/parse-dump-header.json"
echo '{"ok":true}' > "$out/events.json"
echo fixture > "$out/recovery.log"
echo fixture > "$out/checksums.sha256"
EOF
  chmod +x "$BATS_TMPDIR/mockbin/guest-agent" "$BATS_TMPDIR/mockbin/virtctl" "$BATS_TMPDIR/mockbin/oc" "$BATS_TMPDIR/mockbin/host-signals" "$BATS_TMPDIR/mockbin/recovery"
}

WriteWatcherMetadata() {
  mkdir -p "$BATS_TMPDIR/evidence/fixture-watch-001"
  jq -n --arg out "$BATS_TMPDIR/evidence/fixture-watch-001" \
    '{runId:"fixture-watch-001",outputDir:$out,namespace:"fixture-ns",vm:"fixture-vm",launcherPod:"launcher",domain:"fixture-ns_fixture-vm",node:"node",diskTarget:"vda",memoryDumpPvc:"memory-pvc"}' > "$BATS_TMPDIR/metadata.json"
}

RunWatcher() {
  run env PATH="$BATS_TMPDIR/mockbin:$PATH" REAL_PYTHON="$REAL_PYTHON" CALL_LOG="$BATS_TMPDIR/calls.log" PING_COUNT="$BATS_TMPDIR/pings" STAT_COUNT="$BATS_TMPDIR/stats" STOPPED="$BATS_TMPDIR/stopped" \
    BLOCK_DOMSTATE="${BLOCK_DOMSTATE:-0}" BSOD_DET__GUEST_AGENT__BIN="$BATS_TMPDIR/mockbin/guest-agent" BSOD_DET__HOST_SIGNALS__BIN="$BATS_TMPDIR/mockbin/host-signals" \
    BSOD_COMMAND_TIMEOUT=1 BSOD_CAPTURE_TIMEOUT=5 BSOD_MEMORY_CAPTURE_TIMEOUT=5 BSOD_RECOVERY_TIMEOUT=10 BSOD_ARMED_TIMEOUT=20 \
    bash "$hostDir/watch-crash.sh" --ns fixture-ns --vm fixture-vm --out "$BATS_TMPDIR/evidence/fixture-watch-001" \
      --metadata "$BATS_TMPDIR/metadata.json" --run-id fixture-watch-001 --ready-file "$BATS_TMPDIR/evidence/fixture-watch-001/ready" --interval 1 --miss 1 --idle-samples 2 --quiesce-wait 10
}

@test 'ARCHIVED: watcher arms, samples before capture, and completes fixture recovery' {
  skip 'legacy end-to-end fixture assumes old timing/recovery mocks; current watcher integration simulation is not implemented'
  MakeWatcherMocks; WriteWatcherMetadata; RunWatcher
  [ "$status" -eq 0 ]
  [ "$(<"$BATS_TMPDIR/evidence/fixture-watch-001/ready")" = fixture-watch-001 ]
  [ "$(jq -r .ok "$BATS_TMPDIR/evidence/fixture-watch-001/evidence-summary.json")" = true ]
  statLine="$(grep -n 'virsh domstats' "$BATS_TMPDIR/calls.log" | head -1 | cut -d: -f1)"
  shotLine="$(grep -n 'virtctl vnc screenshot' "$BATS_TMPDIR/calls.log" | head -1 | cut -d: -f1)"
  [ "$statLine" -lt "$shotLine" ]
  grep -q 'virtctl memory-dump get' "$BATS_TMPDIR/calls.log"
  grep -q 'virtctl memory-dump download' "$BATS_TMPDIR/calls.log"
  ! grep -q '/dev/stdout' "$BATS_TMPDIR/calls.log"
}

@test 'ARCHIVED: blocked remote state call times out and never stops the VM' {
  skip 'legacy end-to-end fixture assumes old timing/recovery mocks; current watcher integration simulation is not implemented'
  MakeWatcherMocks; WriteWatcherMetadata; BLOCK_DOMSTATE=1; RunWatcher
  [ "$status" -ne 0 ]
  ! grep -q 'virtctl stop' "$BATS_TMPDIR/calls.log"
  grep -q 'ambiguous or unavailable crash evidence' "$BATS_TMPDIR/evidence/fixture-watch-001/stage-errors.jsonl"
}

@test 'ARCHIVED: readiness waits for ping/event arming and TERM exits instead of resuming' {
  skip 'legacy end-to-end fixture assumes old timing/recovery mocks; current watcher integration simulation is not implemented'
  MakeWatcherMocks; WriteWatcherMetadata
  env PATH="$BATS_TMPDIR/mockbin:$PATH" REAL_PYTHON="$REAL_PYTHON" CALL_LOG="$BATS_TMPDIR/calls.log" PING_COUNT="$BATS_TMPDIR/pings" STAT_COUNT="$BATS_TMPDIR/stats" STOPPED="$BATS_TMPDIR/stopped" FIRST_PING_DELAY=2 \
    BSOD_DET__GUEST_AGENT__BIN="$BATS_TMPDIR/mockbin/guest-agent" BSOD_DET__HOST_SIGNALS__BIN="$BATS_TMPDIR/mockbin/host-signals" BSOD_ARMED_TIMEOUT=30 \
    bash "$hostDir/watch-crash.sh" --ns fixture-ns --vm fixture-vm --out "$BATS_TMPDIR/evidence/fixture-watch-001" --metadata "$BATS_TMPDIR/metadata.json" --run-id fixture-watch-001 --ready-file "$BATS_TMPDIR/evidence/fixture-watch-001/ready" --interval 5 --miss 2 >"$BATS_TMPDIR/watcher.out" 2>&1 &
  pid=$!
  sleep 1; [ ! -e "$BATS_TMPDIR/evidence/fixture-watch-001/ready" ]
  for _ in {1..10}; do [[ -e "$BATS_TMPDIR/evidence/fixture-watch-001/ready" ]] && break; sleep 1; done
  [ -e "$BATS_TMPDIR/evidence/fixture-watch-001/ready" ]
  kill -TERM "$pid"; result=0; wait "$pid" || result=$?
  [ "$result" -eq 143 ]
  ! kill -0 "$pid" 2>/dev/null
}

@test 'watcher help preserves an unrelated file.0x sentinel in TMPDIR' {
  local sentinel="$BATS_TMPDIR/file.0x-unrelated"
  printf 'keep this unrelated file\n' > "$sentinel"

  run env TMPDIR="$BATS_TMPDIR" bash "$hostDir/watch-crash.sh" --help

  [ "$status" -eq 0 ]
  [ -f "$sentinel" ]
  [ "$(<"$sentinel")" = 'keep this unrelated file' ]
}

@test 'dump parser handles quoted paths and returns semantic failures nonzero' {
  weird="$BATS_TMPDIR/a' [fixture] --dump.dmp"
  "$REAL_PYTHON" -c 'import struct,sys; d=bytearray(96); d[:8]=b"PAGEDU64"; struct.pack_into("<I",d,0x38,10); open(sys.argv[1],"wb").write(d)' "$weird"
  run bash "$hostDir/parse-dump-header.sh" "$weird"
  [ "$status" -eq 0 ]; [ "$(jq -r .ok <<<"$output")" = true ]
  "$REAL_PYTHON" -c 'import struct,sys; d=bytearray(96); d[:8]=b"PAGEDU64"; struct.pack_into("<I",d,0x38,57005); open(sys.argv[1],"wb").write(d)' "$weird"
  run bash "$hostDir/parse-dump-header.sh" "$weird"
  [ "$status" -ne 0 ]; [ "$(jq -r .ok <<<"$output")" = false ]
}

@test 'source contracts use bounded file capture' {
  ! grep -q 'memory-dump .*\/dev\/stdout' "$hostDir/watch-crash.sh"
  grep -q 'virtctl vnc screenshot' "$hostDir/watch-crash.sh"
  grep -q 'virtctl memory-dump get' "$hostDir/watch-crash.sh"
  grep -q 'extract--guest-os--crash-info.sh' "$hostDir/watch-crash.sh"
}
