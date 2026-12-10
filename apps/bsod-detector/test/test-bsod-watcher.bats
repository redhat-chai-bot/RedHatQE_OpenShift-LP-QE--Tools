#!/usr/bin/env bats
# bsod-watcher.sh, offline: the watcher's own functions run here against a fake clock and mocked commands; no cluster, VM, crash
# trigger or memory dump is involved. Covered: the crash response from the dump monitor to the evidence summary (CrashResponse and
# StopVMAndRecover, with mocked `oc`, `virtctl`, extractor and summary writer, including the 10s stabilization pause, the bounded
# extraction and the read-only check of the archive it must leave, run by the real reliability.py on tiny dummy archives), the
# memory dump download and the cleanup of the VirtualMachineExport the run created (DownloadMemoryDump), and the --help and
# unknown-argument handling of the script itself. The startup and arming tests run the whole script instead, with mocked commands
# and the real 1 s pause of Arm: without bridge--host-guest.py next to it the watcher stops before any command; with it, the
# arming ping runs the bridge on the target of synthetic preflight metadata and the watcher stops before it arms. They use copies
# of the watcher next to an inert file at the bridge's path, and the shipped watcher next to the real bridge.

load test-helper

setup() {
  typeset watcher="${REPO_ROOT}/src/scripts/host/bsod-watcher.sh"
  typeset -g sentinelDir=''
  setup_temp
  export MOCK_BIN="${BATS_TMPDIR}/mockbin" MOCK_DIR="${BATS_TMPDIR}/mock"
  # A client that escaped the mocks would find no cluster: neither a kubeconfig nor the in-cluster settings of a pod.
  export KUBECONFIG="${BATS_TMPDIR}/no-kubeconfig"; unset KUBERNETES_SERVICE_HOST KUBERNETES_SERVICE_PORT
  REAL_TIMEOUT="$(command -v timeout)"; export REAL_TIMEOUT
  REAL_PYTHON="$(command -v python3)"; export REAL_PYTHON
  mkdir -p "${MOCK_BIN}" "${MOCK_DIR}"
  # The watcher ends by calling Main unconditionally, so load everything before its traps: settings and functions only. Xtrace is
  # left out to keep the output readable; the option line is the only other change.
  [ "$(grep -c '^trap Cleanup EXIT$' "${watcher}")" -eq 1 ]
  export WATCHER_FUNCTIONS="${BATS_TMPDIR}/watcher-functions.sh"
  sed -e 's/^set -euxo pipefail; shopt -s inherit_errexit$/set -euo pipefail; shopt -s inherit_errexit/' \
    -e '/^trap Cleanup EXIT$/,$d' "${watcher}" > "${WATCHER_FUNCTIONS}"
  [ "$(grep -c '^set -euo pipefail; shopt -s inherit_errexit$' "${WATCHER_FUNCTIONS}")" -eq 1 ]
  [ "$(grep -c '^Main ' "${WATCHER_FUNCTIONS}")" -eq 0 ]
  MakeMocks
  export FAKE_CLOCK="${BATS_TMPDIR}/fake-clock.sh"; MakeFakeClock "${FAKE_CLOCK}"
  typeset -g driver="${BATS_TMPDIR}/driver.sh"; MakeDriver "${driver}"
  # The CLI tests run this exact copy, so that nothing the script does relative to its own location reaches the repository.
  typeset -g appWatcher="${BATS_TMPDIR}/app/src/scripts/host/bsod-watcher.sh"
  mkdir -p "${appWatcher%/*}"; cp "${watcher}" "${appWatcher}"
  true
}

teardown() {
  # Only the directory the CLI test created; never a path inherited from the environment.
  [[ "${sentinelDir:-}" != /tmp/bsod-watcher-sentinel.* ]] || rm -rf "${sentinelDir}"
  teardown_temp
}

# MakeMocks: every command the tested functions run, each recorded in order in MOCK_DIR/calls; anything unexpected is also recorded
# in MOCK_DIR/unexpected and fails. MOCK_BIN holds the shared timeout(1) shim and summary writer; MOCK_BIN/recovery holds the `oc`
# and `virtctl` of the stop and recovery, MOCK_BIN/export those of the memory dump export, MOCK_BIN/arm the bridge stand-in and
# the `python3`, `oc` and `virtctl` of the arming tests, and MOCK_BIN/real the `oc` and `virtctl` of the shipped watcher's
# arming test. Only the driver, RunCli and RunArm put them first on PATH; the driver points the watcher's script directory at
# MOCK_DIR/host for the extractor and reliability.py.
MakeMocks() {
  mkdir -p "${MOCK_BIN}/recovery" "${MOCK_BIN}/export" "${MOCK_BIN}/arm" "${MOCK_BIN}/real" "${MOCK_DIR}/host"
  cat > "${MOCK_BIN}/timeout" <<'EOF'
#!/usr/bin/env bash
# Recording shim: logs the arguments of each timeout(1) call, then runs the real timeout(1).
set -euo pipefail; shopt -s inherit_errexit
printf '%s\n' "$*" >> "${MOCK_DIR}/timeout-calls"
exec "${REAL_TIMEOUT}" "$@"
EOF
  cat > "${MOCK_BIN}/python3" <<'EOF'
#!/usr/bin/env bash
# Mock python3: the evidence summary writer is only recorded; the read-only archive check of a dummy archive runs the real
# reliability.py (linked into MOCK_DIR/host). Anything else is unexpected.
set -euo pipefail; shopt -s inherit_errexit
printf 'python3 %s\n' "$*" >> "${MOCK_DIR}/calls"
[[ "${1:-}" == "${MOCK_DIR}/host/reliability.py" ]] || { printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97; }
case "${2:-} ${3:-} ${4:-} ${5:-}" in
  ('write-summary '*) ;;
  ("validate-artifact --type archive --path") exec "${REAL_PYTHON}" -B "$@";;
  (*) printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97;;
esac
true
EOF
  cat > "${MOCK_BIN}/recovery/oc" <<'EOF'
#!/usr/bin/env bash
# Mock oc: at the first probe the VM is Stopped, its launcher pod is gone and the guest PVC is Bound; anything else fails.
set -euo pipefail; shopt -s inherit_errexit
printf 'oc %s\n' "$*" >> "${MOCK_DIR}/calls"
case "$*" in
  ('--request-timeout='*'s get vm synthetic-vm -o jsonpath={.status.printableStatus} -n synthetic-ns') printf 'Stopped';;
  ('--request-timeout='*'s get pod virt-launcher-synthetic --ignore-not-found -o name -n synthetic-ns') ;;
  ('--request-timeout='*'s get pvc synthetic-pvc -o jsonpath={.status.phase}{"/"}{.metadata.deletionTimestamp} -n synthetic-ns')
    printf 'Bound/';;
  (*) printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97;;
esac
true
EOF
  cat > "${MOCK_BIN}/recovery/virtctl" <<'EOF'
#!/usr/bin/env bash
# Mock virtctl: only the VM stop request is expected.
set -euo pipefail; shopt -s inherit_errexit
printf 'virtctl %s\n' "$*" >> "${MOCK_DIR}/calls"
[[ "$*" == 'stop synthetic-vm -n synthetic-ns' ]] || { printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97; }
true
EOF
  cat > "${MOCK_BIN}/export/oc" <<'EOF'
#!/usr/bin/env bash
# Mock oc: creates the run's export (the submitted object is kept in MOCK_DIR/export-create.json and a UID printed), reports it
# Ready and accepts the raw DELETE of exactly that export (its DeleteOptions are kept in MOCK_DIR/export-delete.json); anything
# else, such as listing or deleting other exports, fails.
set -euo pipefail; shopt -s inherit_errexit
typeset exportPath='/apis/export.kubevirt.io/v1beta1/namespaces/synthetic-ns/virtualmachineexports/bsod-memdump-synthetic-run'
printf 'oc %s\n' "$*" >> "${MOCK_DIR}/calls"
case "$*" in
  ('--request-timeout=30s create -f - -o jsonpath={.metadata.uid}') cat > "${MOCK_DIR}/export-create.json"; printf 'synthetic-uid';;
  ('--request-timeout=30s get virtualmachineexport bsod-memdump-synthetic-run -n synthetic-ns -o jsonpath={.status.phase}')
    printf 'Ready';;
  ("--request-timeout=30s delete -f - --raw ${exportPath}") cat > "${MOCK_DIR}/export-delete.json";;
  (*) printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97;;
esac
true
EOF
  cat > "${MOCK_BIN}/export/virtctl" <<'EOF'
#!/usr/bin/env bash
# Mock virtctl: only an export download is expected; it writes a synthetic dump to --output and exits with MOCK_DOWNLOAD_STATUS.
set -euo pipefail; shopt -s inherit_errexit
typeset output=''
printf 'virtctl %s\n' "$*" >> "${MOCK_DIR}/calls"
[[ "${1:-} ${2:-}" == 'vmexport download' ]] || { printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97; }
while (($#)); do
    if [[ "${1}" == --output ]]; then output="${2:?}"; shift 2; else shift; fi
done
printf 'synthetic dump\n' > "${output:?}"
exit "${MOCK_DOWNLOAD_STATUS:?}"
EOF
  cat > "${MOCK_DIR}/host/extract--guest-os--crash-info.sh" <<'EOF'
#!/usr/bin/env bash
# Mock offline extractor: records its arguments, sleeps MOCK_EXTRACT_SLEEP seconds, writes the dummy archive MOCK_EXTRACT_ARCHIVE
# names into the run directory with `tar zc -C <dir> ./` as the real extractor does (complete: a page file copy and both EVTX
# logs; partial: no System.evtx; corrupt: not a gzip stream; two: two archives; none), reports its exit status on STDERR and
# exits with MOCK_EXTRACT_STATUS.
set -euo pipefail; shopt -s inherit_errexit
typeset tree="${MOCK_DIR}/extract-tree" archive="${MOCK_DIR}/out/guest-fs--crash-info--sda3.tgz"
printf 'extract %s\n' "$*" >> "${MOCK_DIR}/calls"
sleep "${MOCK_EXTRACT_SLEEP:-0}"
rm -rf "${tree}"; mkdir -p "${tree}/Windows/System32/winevt/Logs"
printf 'synthetic page file copy' > "${tree}/MEMORY.DMP"
printf 'ElfFile\000synthetic' > "${tree}/Windows/System32/winevt/Logs/System.evtx"
printf 'ElfFile\000synthetic' > "${tree}/Windows/System32/winevt/Logs/Application.evtx"
case "${MOCK_EXTRACT_ARCHIVE:-complete}" in
  (complete) tar zc -C "${tree}/" ./ > "${archive}";;
  (partial) rm "${tree}/Windows/System32/winevt/Logs/System.evtx"; tar zc -C "${tree}/" ./ > "${archive}";;
  (corrupt) printf 'not a gzip stream' > "${archive}";;
  (two) tar zc -C "${tree}/" ./ > "${archive}"; tar zc -C "${tree}/" ./ > "${archive%sda3.tgz}sda2.tgz";;
  (none) ;;
esac
echo "mock extractor: exiting with status ${MOCK_EXTRACT_STATUS:?}" >&2
exit "${MOCK_EXTRACT_STATUS}"
EOF
  ln -s "${REPO_ROOT}/src/scripts/host/reliability.py" "${MOCK_DIR}/host/reliability.py"
  cat > "${MOCK_BIN}/arm/bridge" <<'EOF'
#!/usr/bin/env bash
# Bridge stand-in, run by the python3 mock below for `python3 .../bridge--host-guest.py`: accepts only `ping`, records it in
# MOCK_DIR/calls as `bridge ping` and, in MOCK_DIR/bridge-env, every BSOD_DET__ variable it got except the BSOD_DET__TIMEOUT__ARMED
# that the test itself passes to the watcher, and exits with MOCK_PING_STATUS.
set -euo pipefail; shopt -s inherit_errexit
typeset name='' targetEnv=''
typeset -a nameArr=()
printf 'bridge %s\n' "$*" >> "${MOCK_DIR}/calls"
[[ "$*" == ping ]] || { printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97; }
mapfile -t nameArr < <(compgen -e | LC_ALL=C sort)
for name in "${nameArr[@]}"; do
    [[ "${name}" != BSOD_DET__* || "${name}" == BSOD_DET__TIMEOUT__ARMED ]] || targetEnv+="${targetEnv:+ }${name}=${!name}"
done
printf '%s\n' "${targetEnv}" >> "${MOCK_DIR}/bridge-env"
exit "${MOCK_PING_STATUS:?}"
EOF
  cat > "${MOCK_BIN}/arm/python3" <<'EOF'
#!/usr/bin/env bash
# Mock python3: the bridge file at the watcher's sibling path is never run; like python3, a missing file fails with status 2, else
# the call goes to the bridge stand-in above. The evidence summary writer is only recorded. Anything else fails.
set -euo pipefail; shopt -s inherit_errexit
printf 'python3 %s\n' "$*" >> "${MOCK_DIR}/calls"
case "${1:-}" in
  (*/bridge--host-guest.py)
    [[ -e "${1}" ]] || { echo "mock python3: can't open file '${1}'" >&2; exit 2; }
    shift; exec "${MOCK_BIN}/arm/bridge" "$@";;
  (*/reliability.py) [[ "${2:-}" == write-summary ]] || { printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97; };;
  (*) printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97;;
esac
true
EOF
  cat > "${MOCK_BIN}/arm/oc" <<'EOF'
#!/usr/bin/env bash
# Mock oc: only the pvpanic event watch is expected, and it ends at once, so the watcher stops before it arms. Anything else fails.
set -euo pipefail; shopt -s inherit_errexit
typeset eventWatch='--request-timeout=60s get events -n synthetic-ns --watch-only'
eventWatch+=' --field-selector reason=Panicked,involvedObject.name=synthetic-vm -o name'
printf 'oc %s\n' "$*" >> "${MOCK_DIR}/calls"
[[ "$*" == "${eventWatch}" ]] || { printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97; }
true
EOF
  cat > "${MOCK_BIN}/real/oc" <<'EOF'
#!/usr/bin/env bash
# Mock oc for the shipped watcher and the real bridge: answers the bridge's guest-ping on the synthetic target with an empty QMP
# return (or, with MOCK_PING_TRANSPORT=fail, refuses it as a transport error), and ends the pvpanic event watch at once, so the
# watcher stops before it arms. Anything else fails.
set -euo pipefail; shopt -s inherit_errexit
typeset eventWatch='--request-timeout=60s get events -n synthetic-ns --watch-only'
eventWatch+=' --field-selector reason=Panicked,involvedObject.name=synthetic-vm -o name'
printf 'oc %s\n' "$*" >> "${MOCK_DIR}/calls"
case "$*" in
  ("${eventWatch}") ;;
  (*' -- virsh qemu-agent-command --timeout 10 synthetic-ns_synthetic-vm {"execute": "guest-ping"}')
    [[ "${MOCK_PING_TRANSPORT:-ok}" != fail ]] || { echo 'error: synthetic transport failure' >&2; exit 1; }
    printf '{"return": {}}\n';;
  (*) printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"; exit 97;;
esac
true
EOF
  cat > "${MOCK_BIN}/arm/virtctl" <<'EOF'
#!/usr/bin/env bash
# Mock virtctl: nothing is expected before the watcher arms.
set -euo pipefail; shopt -s inherit_errexit
printf 'virtctl %s\n' "$*" >> "${MOCK_DIR}/calls"
printf '%s\n' "$*" >> "${MOCK_DIR}/unexpected"
exit 97
EOF
  cp "${MOCK_BIN}/arm/virtctl" "${MOCK_BIN}/real/virtctl"
  cat > "${MOCK_DIR}/preflight-stand-in.sh" <<'EOF'
#!/usr/bin/env bash
# Stand-in for preflight-rhov.sh in watcher copies: preflight must not run in the tests that use it, so running it is recorded as
# unexpected.
printf 'preflight-rhov.sh %s\n' "$*" >> "${MOCK_DIR}/calls"
printf 'preflight-rhov.sh %s\n' "$*" >> "${MOCK_DIR}/unexpected"
exit 97
EOF
  chmod +x "${MOCK_BIN}/timeout" "${MOCK_BIN}/python3" "${MOCK_BIN}/recovery/oc" "${MOCK_BIN}/recovery/virtctl" \
    "${MOCK_BIN}/export/oc" "${MOCK_BIN}/export/virtctl" "${MOCK_DIR}/host/extract--guest-os--crash-info.sh" \
    "${MOCK_BIN}/arm/bridge" "${MOCK_BIN}/arm/python3" "${MOCK_BIN}/arm/oc" "${MOCK_BIN}/arm/virtctl" "${MOCK_BIN}/real/oc" \
    "${MOCK_BIN}/real/virtctl"
  true
}

# MakeFakeClock PATH: writes the fake clock that the driver sources at top level. Once unset, SECONDS is a plain variable that only
# the fake sleep moves; each sleep is logged to MOCK_DIR/clock and also recorded in MOCK_DIR/calls as `sleep SECONDS`, so that the
# tests see where a pause falls between the mocked commands.
MakeFakeClock() {
  cat > "${1:?}" <<'EOF'
unset SECONDS; typeset -i SECONDS=0
function sleep () {
    typeset fakeSeconds="${1:-}"
    [[ "${fakeSeconds}" =~ ^[1-9][0-9]*$ ]] || { echo "fake sleep: unexpected duration '${fakeSeconds}'" >&2; exit 98; }
    SECONDS=$((SECONDS + fakeSeconds))
    echo "sleep ${fakeSeconds} now=${SECONDS}" >> "${MOCK_DIR}/clock"
    echo "sleep ${fakeSeconds}" >> "${MOCK_DIR}/calls"
    true
}
EOF
  true
}

# MakeDriver PATH: writes the script that runs one watcher function against the mocks.
MakeDriver() {
  cat > "${1:?}" <<'EOF'
#!/usr/bin/env bash
# driver.sh MOCK_SET FUNCTION ARG...: runs the watcher's FUNCTION once with the mocks of MOCK_BIN/MOCK_SET first on PATH, the
# synthetic run below and the fake clock, and writes `status=EXIT_STATUS end=FAKE_TIME` to MOCK_DIR/result.
set -euo pipefail; shopt -s inherit_errexit
typeset mockSet="${1:?}"; (($#)) && shift
typeset tool=''
source "${WATCHER_FUNCTIONS}"
declare -F "${1:?}" >/dev/null
export PATH="${MOCK_BIN}/${mockSet}:${MOCK_BIN}:${PATH}"
for tool in oc virtctl; do
    [[ "$(command -v "${tool}")" == "${MOCK_BIN}/${mockSet}/${tool}" ]] || { echo "driver: ${tool} is not the mock" >&2; exit 96; }
done
[[ "$(command -v python3)" == "${MOCK_BIN}/python3" && "$(command -v timeout)" == "${MOCK_BIN}/timeout" ]] ||
    { echo 'driver: python3 or timeout is not the mock' >&2; exit 96; }
scriptDir="${MOCK_DIR}/host"
cfgArr[ns]=synthetic-ns; cfgArr[vm]=synthetic-vm
metaArr[launcherPod]=virt-launcher-synthetic; metaArr[guestPvc]=synthetic-pvc; metaArr[memoryDumpPvc]=synthetic-memdump-pvc
runId=synthetic-run; outDir="${MOCK_DIR}/out"; metadataFile="${outDir}/recovery-metadata.json"
runDir="${MOCK_DIR}/rundir"; mkdir -p "${runDir}"
stageErrors="${outDir}/stage-errors.jsonl"; pipelineLog="${outDir}/watcher.log"
mkdir -p "${outDir}"; : > "${stageErrors}"; : > "${pipelineLog}"
: > "${MOCK_DIR}/calls"; : > "${MOCK_DIR}/clock"; : > "${MOCK_DIR}/timeout-calls"
# Stand-ins for the evidence capture and dump monitor that precede the stop (not under test here), recorded in MOCK_DIR/calls.
function CaptureCrashEvidence () { printf 'CaptureCrashEvidence %s\n' "$*" >> "${MOCK_DIR}/calls"; true; }
function WaitForDumpMonitor () { printf 'WaitForDumpMonitor\n' >> "${MOCK_DIR}/calls"; true; }
# Fake clock (see MakeFakeClock): only the fake sleep moves SECONDS.
source "${FAKE_CLOCK}"
trap 'printf "status=%s end=%s\n" "$?" "${SECONDS}" > "${MOCK_DIR}/result"' EXIT
"$@"
true
EOF
  true
}

# RunResponse EXTRACT_STATUS FUNCTION ARG...: runs the watcher function with the stop and recovery mocks and that extractor exit
# status; extractArchive (default complete), extractSleep (default 0) and recoveryTimeout (default: the watcher's own) select the
# mock extractor's archive, its delay and BSOD_DET__TIMEOUT__RECOVERY. Its output is printed so that a failing test shows the
# watcher log.
RunResponse() {
  typeset extractStatus="${1:?}"; (($#)) && shift
  typeset -a envArr=(MOCK_EXTRACT_STATUS="${extractStatus}" MOCK_EXTRACT_ARCHIVE="${extractArchive:-complete}"
    MOCK_EXTRACT_SLEEP="${extractSleep:-0}")
  [[ -z "${recoveryTimeout:-}" ]] || envArr+=(BSOD_DET__TIMEOUT__RECOVERY="${recoveryTimeout}")
  rm -f "${MOCK_DIR}/result" "${MOCK_DIR}/unexpected"
  run env "${envArr[@]}" bash "${driver}" recovery "$@"
  printf '%s\n' "${output}"
  true
}

# RunExport DOWNLOAD_STATUS TARGET: runs DownloadMemoryDump TARGET with the export mocks and that download exit status; its output
# is printed so that a failing test shows it.
RunExport() {
  typeset downloadStatus="${1:?}"; (($#)) && shift
  rm -f "${MOCK_DIR}/result" "${MOCK_DIR}/unexpected" "${MOCK_DIR}/export-create.json" "${MOCK_DIR}/export-delete.json"
  run env MOCK_DOWNLOAD_STATUS="${downloadStatus}" bash "${driver}" export DownloadMemoryDump "${1:?}"
  printf '%s\n' "${output}"
  true
}

# RunCli [VAR=VALUE...] COMMAND ARG...: runs the command with those variables and the mocks first on PATH, so that a command the
# watcher script ran would be recorded (see AssertNoMockCalls) instead of reaching a real client; its output is printed so that
# a failing test shows it.
RunCli() {
  run env PATH="${MOCK_BIN}/recovery:${MOCK_BIN}:${PATH}" "$@"
  printf '%s\n' "${output}"
  true
}

# AssertNoMockCalls: no mocked command (oc, virtctl, python3 or timeout) was run.
AssertNoMockCalls() {
  [ ! -e "${MOCK_DIR}/calls" ]
  [ ! -e "${MOCK_DIR}/timeout-calls" ]
  [ ! -e "${MOCK_DIR}/unexpected" ]
  true
}

# MakeWatcherCopy DIR [bridge]: copies the watcher into DIR next to a preflight-rhov.sh stand-in that must not run and, with
# `bridge`, an inert file at the bridge's sibling path (the python3 mock never runs it, so only its presence matters).
MakeWatcherCopy() {
  typeset dir="${1:?}"; (($#)) && shift
  mkdir -p "${dir}"; cp "${REPO_ROOT}/src/scripts/host/bsod-watcher.sh" "${dir}/"
  cp "${MOCK_DIR}/preflight-stand-in.sh" "${dir}/preflight-rhov.sh"; chmod +x "${dir}/preflight-rhov.sh"
  [[ "${1:-}" != bridge ]] || printf '# Inert stand-in: only the presence of this file matters.\n' > "${dir}/bridge--host-guest.py"
  true
}

# RunArm DIR PING_STATUS [VAR=VALUE...]: runs DIR/bsod-watcher.sh on synthetic preflight metadata with the arming mocks first on
# PATH, no inherited BSOD_DET__ setting besides the given ones, and the bridge stand-in exiting with PING_STATUS. A passing ping
# is followed by the event watch, which the mock ends at once, so the watcher always stops before it arms. Its output is printed
# so that a failing test shows it.
RunArm() {
  typeset dir="${1:?}"; (($#)) && shift
  typeset pingStatus="${1:?}"; (($#)) && shift
  typeset outDir="${BATS_TMPDIR}/evidence/synthetic-run"
  rm -rf "${MOCK_DIR}/calls" "${MOCK_DIR}/timeout-calls" "${MOCK_DIR}/unexpected" "${MOCK_DIR}/bridge-env" "${outDir}"
  jq -n --arg outputDir "$(realpath -m "${outDir}")" '{schema: 2, runId: "synthetic-run", outputDir: $outputDir,
    namespace: "synthetic-ns", vm: "synthetic-vm", launcherPod: "virt-launcher-synthetic", domain: "synthetic-ns_synthetic-vm",
    node: "synthetic-node", guestPvc: "synthetic-pvc", diskTarget: "vda", memoryDumpPvc: "synthetic-memdump-pvc"}' \
    > "${BATS_TMPDIR}/metadata.json"
  unset "${!BSOD_DET__@}"
  run env PATH="${MOCK_BIN}/arm:${MOCK_BIN}:${PATH}" TMPDIR="${BATS_TMPDIR}" MOCK_PING_STATUS="${pingStatus}" \
    BSOD_DET__TIMEOUT__ARMED=60 "$@" bash "${dir}/bsod-watcher.sh" --ns synthetic-ns --vm synthetic-vm --out "${outDir}" \
    --metadata "${BATS_TMPDIR}/metadata.json" --run-id synthetic-run --ready-file "${outDir}/watcher-ready"
  printf '%s\n' "${output}"
  true
}

# AssertStoppedBeforeArming STAGE_ERROR [mocked|real]: the watcher exited 1 with that one preflight stage error, published no
# readiness (no --ready-file) and ran no unexpected command. With the mocked python3 (the default), the evidence summary writer
# ran last; with the real one, it wrote the evidence summary.
AssertStoppedBeforeArming() {
  [ "${status}" -eq 1 ]
  [ ! -e "${BATS_TMPDIR}/evidence/synthetic-run/watcher-ready" ]
  [ ! -e "${MOCK_DIR}/unexpected" ]
  [ "$(jq -sc 'map([.stage, .error])' "${BATS_TMPDIR}/evidence/synthetic-run/stage-errors.jsonl")" = "[[\"preflight\",\"${1:?}\"]]" ]
  if [[ "${2:-mocked}" == real ]]; then
    [ -s "${BATS_TMPDIR}/evidence/synthetic-run/evidence-summary.json" ]
  else
    [ "$(tail -n 1 "${MOCK_DIR}/calls" | cut -d ' ' -f 3)" = write-summary ]
  fi
  true
}

# AssertBridgePing DIR: the watcher pinged exactly once, as `python3 DIR/bridge--host-guest.py ping` within the 15 s bound, and
# the bridge got only its target variables BSOD_DET__NS, BSOD_DET__VM__NAME and BSOD_DET__POD__NAME.
AssertBridgePing() {
  typeset dir="${1:?}"; (($#)) && shift
  typeset pingCall="python3 ${dir}/bridge--host-guest.py ping"
  [ "$(grep ' ping$' "${MOCK_DIR}/timeout-calls")" = "--signal=TERM --kill-after=5 15 ${pingCall}" ]
  [ "$(grep -e '^bridge ' -e '^python3 .* ping$' "${MOCK_DIR}/calls")" = "${pingCall}"$'\n''bridge ping' ]
  [ "$(<"${MOCK_DIR}/bridge-env")" = \
    'BSOD_DET__NS=synthetic-ns BSOD_DET__POD__NAME=virt-launcher-synthetic BSOD_DET__VM__NAME=synthetic-vm' ]
  true
}

@test 'watcher response: the VM is stopped right after the dump monitor, with no event-log probe or wait' {
  RunResponse 0 CrashResponse paused
  [ "${status}" -eq 0 ]
  [ ! -e "${MOCK_DIR}/unexpected" ]
  # The only pause is the 10 s stabilization wait after the extraction: no event-log wait (formerly up to 600 s of probes into the
  # virt-launcher pod) comes between the dump monitor and the stop.
  [ "$(<"${MOCK_DIR}/result")" = 'status=0 end=10' ]
  [ "$(<"${MOCK_DIR}/clock")" = 'sleep 10 now=10' ]
  [ "$(head -n 3 "${MOCK_DIR}/calls")" = "$(printf '%s\n' 'CaptureCrashEvidence paused' WaitForDumpMonitor \
    'virtctl stop synthetic-vm -n synthetic-ns')" ]
  [ "$(cat "${MOCK_DIR}/calls" "${MOCK_DIR}/timeout-calls" | grep -c -i -e powershell -e evtx)" -eq 0 ]
  # The rest is StopVMAndRecover (see the recovery tests), which ends with the evidence summary.
  [ "$(tail -n 1 "${MOCK_DIR}/calls" | cut -d ' ' -f 1-3)" = "python3 ${MOCK_DIR}/host/reliability.py write-summary" ]
  [ ! -s "${MOCK_DIR}/out/stage-errors.jsonl" ]
  grep -q 'corroborated crash/freeze detected (domstate=paused)$' "${MOCK_DIR}/out/watcher.log"
}

@test 'watcher memory export: the dump downloads through --port-forward and only the export the run created is deleted' {
  typeset target="${MOCK_DIR}/out/.vm-memory.elf.tmp" downloadStatus=''
  typeset exportPath='/apis/export.kubevirt.io/v1beta1/namespaces/synthetic-ns/virtualmachineexports/bsod-memdump-synthetic-run'
  typeset downloadCall="virtctl vmexport download bsod-memdump-synthetic-run -n synthetic-ns --output ${target}"
  downloadCall+=' --format gzip --port-forward --insecure --keep-vme'
  for downloadStatus in 0 1; do
    echo "case: download exit status ${downloadStatus}"
    RunExport "${downloadStatus}" "${target}"
    [ "${status}" -eq "${downloadStatus}" ]
    [ ! -e "${MOCK_DIR}/unexpected" ]
    # In order: the run creates its own export of the memory-dump PVC, waits until it is Ready, downloads it once through the API
    # server (--port-forward) instead of the export Route, and then, whatever the download's outcome, deletes that export by name
    # with its UID as precondition. No other export on the PVC is listed or deleted. (Pauses of the progress loop are left out:
    # their number depends on when the background download ends.)
    [ "$(grep -v '^sleep ' "${MOCK_DIR}/calls")" = "$(printf '%s\n' 'oc --request-timeout=30s create -f - -o jsonpath={.metadata.uid}' \
      'oc --request-timeout=30s get virtualmachineexport bsod-memdump-synthetic-run -n synthetic-ns -o jsonpath={.status.phase}' \
      "${downloadCall}" "oc --request-timeout=30s delete -f - --raw ${exportPath}")" ]
    jq -e '. == {apiVersion: "export.kubevirt.io/v1beta1", kind: "VirtualMachineExport",
      metadata: {name: "bsod-memdump-synthetic-run", namespace: "synthetic-ns"},
      spec: {source: {apiGroup: "", kind: "PersistentVolumeClaim", name: "synthetic-memdump-pvc"}, ttlDuration: "12h"}}' \
      "${MOCK_DIR}/export-create.json" >/dev/null
    jq -e '. == {kind: "DeleteOptions", apiVersion: "v1", propagationPolicy: "Background", preconditions: {uid: "synthetic-uid"}}' \
      "${MOCK_DIR}/export-delete.json" >/dev/null
    grep -q '^deleted VirtualMachineExport bsod-memdump-synthetic-run (uid synthetic-uid)$' "${MOCK_DIR}/out/watcher.log"
    if ((downloadStatus == 0)); then
      [ ! -s "${MOCK_DIR}/out/stage-errors.jsonl" ]
      [ "$(<"${target}")" = 'synthetic dump' ]
    else
      [ "$(jq -sc 'map([.stage, .error])' "${MOCK_DIR}/out/stage-errors.jsonl")" = '[["memory","virtctl vmexport download failed"]]' ]
    fi
  done
}

@test 'watcher recovery: the evidence summary follows a successful extraction after the 10 s stabilization pause' {
  RunResponse 0 StopVMAndRecover
  [ "${status}" -eq 0 ]
  [ ! -e "${MOCK_DIR}/unexpected" ]
  # Ready at the first probe, so the only pause is the 10 s stabilization wait after the extraction.
  [ "$(<"${MOCK_DIR}/result")" = 'status=0 end=10' ]
  [ "$(<"${MOCK_DIR}/clock")" = 'sleep 10 now=10' ]
  [ "$(head -n 1 "${MOCK_DIR}/calls")" = 'virtctl stop synthetic-vm -n synthetic-ns' ]
  [ "$(grep -c '^oc ' "${MOCK_DIR}/calls")" -eq 3 ]
  # The extractor gets the run metadata within its 3600 s default bound; the archive it wrote passes the read-only check;
  # after the pause, the summary writer runs with the summary contract arguments.
  typeset archive="${MOCK_DIR}/out/guest-fs--crash-info--sda3.tgz"
  typeset -a summaryArgArr=(--out "${MOCK_DIR}/out" --stage-errors "${MOCK_DIR}/out/stage-errors.jsonl" --mode natural-rhov
    --vm synthetic-vm --namespace synthetic-ns --run-id synthetic-run --filename evidence-summary.json)
  [ "$(tail -n 4 "${MOCK_DIR}/calls")" = "$(printf '%s\n' "extract --metadata ${MOCK_DIR}/out/recovery-metadata.json" \
    "python3 ${MOCK_DIR}/host/reliability.py validate-artifact --type archive --path ${archive}" \
    'sleep 10' "python3 ${MOCK_DIR}/host/reliability.py write-summary ${summaryArgArr[*]}")" ]
  typeset extractCall="--signal=TERM --kill-after=5 3600 ${MOCK_DIR}/host/extract--guest-os--crash-info.sh"
  extractCall+=" --metadata ${MOCK_DIR}/out/recovery-metadata.json"
  grep -qxF -- "${extractCall}" "${MOCK_DIR}/timeout-calls"
  [ "$(grep -c -- '^--signal=TERM --kill-after=5 900 python3 ' "${MOCK_DIR}/timeout-calls")" -eq 2 ]
  [ ! -s "${MOCK_DIR}/out/stage-errors.jsonl" ]
  grep -q 'guest PVC synthetic-pvc Bound; starting the offline extraction$' "${MOCK_DIR}/out/watcher.log"
  grep -q 'extraction archive guest-fs--crash-info--sda3.tgz is complete$' "${MOCK_DIR}/out/watcher.log"
  grep -q 'waiting for recovery artifacts to stabilize\.\.\.$' "${MOCK_DIR}/out/watcher.log"
}

# AssertRecoveryFailed STATUS MESSAGE: the watcher exited with STATUS 1 without the stabilization pause, recorded MESSAGE as its
# only stage error (stage `recovery`) and still wrote the evidence summary, which therefore cannot report success.
AssertRecoveryFailed() {
  [ "${1:?}" -eq 1 ]
  [ ! -e "${MOCK_DIR}/unexpected" ]
  [ "$(<"${MOCK_DIR}/result")" = 'status=1 end=0' ]
  [ ! -s "${MOCK_DIR}/clock" ]
  [ "$(grep -c '^extract ' "${MOCK_DIR}/calls")" -eq 1 ]
  [ "$(tail -n 1 "${MOCK_DIR}/calls" | cut -d ' ' -f 1-3)" = "python3 ${MOCK_DIR}/host/reliability.py write-summary" ]
  [ "$(jq -sc 'map([.stage, .error])' "${MOCK_DIR}/out/stage-errors.jsonl")" = \
    "$(jq -nc --arg m "${2:?}" '[["recovery", $m]]')" ]
}

@test 'watcher recovery: a failed extractor skips the pause, records a recovery error and still gets the evidence summary' {
  RunResponse 3 StopVMAndRecover
  AssertRecoveryFailed "${status}" 'offline extraction failed with status 3 (124: BSOD_DET__TIMEOUT__RECOVERY expired)'
  [ "$(grep -c '^python3 ' "${MOCK_DIR}/calls")" -eq 1 ]
  grep -q '^mock extractor: exiting with status 3$' "${MOCK_DIR}/out/watcher.log"
}

@test 'watcher recovery: an extraction that outlasts BSOD_DET__TIMEOUT__RECOVERY is stopped and recorded as a failure' {
  typeset -i started=SECONDS
  recoveryTimeout=1 extractSleep=30 RunResponse 0 StopVMAndRecover
  AssertRecoveryFailed "${status}" 'offline extraction failed with status 124 (124: BSOD_DET__TIMEOUT__RECOVERY expired)'
  # Stopped at the 1 s bound (plus at most the 5 s kill grace), not after the extractor's 30 s.
  [ "$((SECONDS - started))" -lt 15 ]
  grep -qF -- "--signal=TERM --kill-after=5 1 ${MOCK_DIR}/host/extract--guest-os--crash-info.sh" "${MOCK_DIR}/timeout-calls"
  [ "$(grep -c '^python3 ' "${MOCK_DIR}/calls")" -eq 1 ]
}

@test 'watcher recovery: success without one complete new archive is a failure, and the rejected file is kept' {
  typeset archive="${MOCK_DIR}/out/guest-fs--crash-info--sda3.tgz" item='' message=''
  typeset -a caseArr=(
    'none|offline extraction wrote 0 new guest-fs--crash-info archives, expected 1'
    'two|offline extraction wrote 2 new guest-fs--crash-info archives, expected 1'
    'partial|extraction archive guest-fs--crash-info--sda3.tgz failed the read-only check (status 1): '
    'corrupt|extraction archive guest-fs--crash-info--sda3.tgz failed the read-only check (status 1): '
    'stale|offline extraction wrote 0 new guest-fs--crash-info archives, expected 1'
  )
  for item in "${caseArr[@]}"; do
    echo "case: ${item%%|*}"
    rm -f "${MOCK_DIR}/out"/guest-fs--crash-info--*.tgz
    extractArchive="${item%%|*}"
    if [[ "${extractArchive}" == stale ]]; then
      # A complete archive left by an earlier extraction does not count for this one, which writes none.
      extractArchive=complete RunResponse 0 StopVMAndRecover
      touch -d '1 hour ago' "${archive}"
      extractArchive=none
    fi
    RunResponse 0 StopVMAndRecover
    message="${item#*|}"
    if [[ "${message}" == *': ' ]]; then
      [ "${status}" -eq 1 ]
      [ "$(jq -sc 'map(.stage)' "${MOCK_DIR}/out/stage-errors.jsonl")" = '["recovery"]' ]
      jq -e --arg m "${message}" '.error | startswith($m) and contains("archive[")' \
        "${MOCK_DIR}/out/stage-errors.jsonl" >/dev/null
      [ ! -e "${MOCK_DIR}/unexpected" ]; [ ! -s "${MOCK_DIR}/clock" ]
    else
      AssertRecoveryFailed "${status}" "${message}"
    fi
    # Nothing the extractor or an earlier run wrote is deleted.
    if [[ "${item%%|*}" != none ]]; then [ -s "${archive}" ]; fi
  done
}

@test 'watcher CLI: --help prints the usage, accepts --no-restart and leaves unrelated file.0x files alone' {
  # An exit-time scan for guestfish caches (file.0x*) would reach either sentinel: one directly under /tmp, where TMPDIR points too
  # (--help itself exits before the watcher creates any temporary directory), and one in the source tree of the watcher copy (see
  # setup), which a scan relative to the script would cover.
  typeset -a sentinelArr=()
  sentinelDir="$(mktemp -d /tmp/bsod-watcher-sentinel.XXXXXX)"
  sentinelArr=("${sentinelDir}/file.0x-unrelated" "${BATS_TMPDIR}/app/src/x/file.0x-unrelated")
  mkdir -p "${sentinelArr[1]%/*}"
  printf 'keep this unrelated file\n' | tee "${sentinelArr[@]}" >/dev/null
  RunCli TMPDIR="${sentinelDir}" bash "${appWatcher}" --no-restart --help
  [ "${status}" -eq 0 ]
  [ "$(grep -c '^usage: bsod-watcher\.sh --ns NS --vm VM --out EVIDENCE_MOUNT_OR_RUN_DIR ' <<<"${output}")" -eq 1 ]
  grep -q '^bsod-watcher: WARN: --no-restart is deprecated and has no effect' <<<"${output}"
  [ "$(<"${sentinelArr[0]}")" = 'keep this unrelated file' ]
  [ "$(<"${sentinelArr[1]}")" = 'keep this unrelated file' ]
  AssertNoMockCalls
}

@test 'watcher CLI: an unknown argument fails with status 1' {
  typeset arg=''
  for arg in --no-such-option --intentional; do
    RunCli bash "${appWatcher}" "${arg}"
    [ "${status}" -eq 1 ]
    grep -qxF "bsod-watcher: ERROR: unknown argument: ${arg}" <<<"${output}"
    AssertNoMockCalls
  done
}

@test 'watcher startup: without bridge--host-guest.py next to it, the watcher stops with a clear error before preflight' {
  typeset dir="${BATS_TMPDIR}/no-bridge/src/scripts/host"
  typeset missingError="bsod-watcher: ERROR: required helper missing: ${dir}/bridge--host-guest.py"
  missingError+=' (the watcher reaches the guest only through it)'
  MakeWatcherCopy "${dir}"
  rm -rf "${MOCK_DIR}/calls" "${MOCK_DIR}/timeout-calls" "${MOCK_DIR}/unexpected"
  # Normal startup, which would run preflight-rhov.sh into a new run directory under --out.
  unset "${!BSOD_DET__@}"
  run env PATH="${MOCK_BIN}/arm:${MOCK_BIN}:${PATH}" TMPDIR="${BATS_TMPDIR}" BSOD_DET__TIMEOUT__ARMED=60 \
    bash "${dir}/bsod-watcher.sh" --ns synthetic-ns --vm synthetic-vm --out "${BATS_TMPDIR}/evidence"
  printf '%s\n' "${output}"
  [ "${status}" -eq 1 ]
  grep -qxF "${missingError}" <<<"${output}"
  # Nothing ran (no preflight, oc, virtctl, python3 or timeout(1)) and no run directory was created.
  AssertNoMockCalls
  [ ! -e "${BATS_TMPDIR}/evidence" ]
  # --help still works without the bridge.
  RunCli bash "${dir}/bsod-watcher.sh" --help
  [ "${status}" -eq 0 ]
  [ "$(grep -c '^usage: bsod-watcher\.sh ' <<<"${output}")" -eq 1 ]
  AssertNoMockCalls
}

@test 'watcher arming: the ping runs the sibling bridge--host-guest.py with BSOD_DET__NS, BSOD_DET__VM__NAME and BSOD_DET__POD__NAME' {
  typeset dir="${BATS_TMPDIR}/bridge/src/scripts/host"
  MakeWatcherCopy "${dir}" bridge
  RunArm "${dir}" 0
  # The ping passed; the event watch, which the mock ends at once, then stops the watcher before it arms.
  AssertStoppedBeforeArming 'event watcher exited before arming'
  AssertBridgePing "${dir}"
  [ "$(grep -c '^oc --request-timeout=60s get events ' "${MOCK_DIR}/calls")" -eq 1 ]
}

@test 'watcher arming: a failed bridge--host-guest.py ping stops the watcher before the event watch' {
  typeset dir="${BATS_TMPDIR}/bridge-fails/src/scripts/host"
  MakeWatcherCopy "${dir}" bridge
  RunArm "${dir}" 1
  AssertStoppedBeforeArming 'bridge--host-guest.py ping failed before arming'
  AssertBridgePing "${dir}"
  [ "$(grep -c '^oc ' "${MOCK_DIR}/calls")" -eq 0 ]
}

@test 'watcher arming: the shipped watcher pings through the real bridge--host-guest.py next to it' {
  # The watcher runs where it is shipped, with the real python3 and timeout(1); only `oc` and `virtctl` are mocks, and the mock
  # `oc` answers the bridge's ping, so neither a cluster nor a guest is reached. The bridge must be shipped next to the watcher;
  # the missing-bridge startup error is covered on a watcher copy above.
  typeset hostDir="${REPO_ROOT}/src/scripts/host"
  typeset pingCall='oc -n synthetic-ns exec virt-launcher-synthetic -c compute -- virsh qemu-agent-command --timeout 10'
  pingCall+=' synthetic-ns_synthetic-vm {"execute": "guest-ping"}'
  typeset -i hadBytecode=0
  [ -r "${hostDir}/bridge--host-guest.py" ]
  [[ ! -e "${hostDir}/__pycache__" ]] || hadBytecode=1
  # env(1) applies the later PATH, which leaves out the arming mocks and the timeout(1) shim.
  RunArm "${hostDir}" 0 PATH="${MOCK_BIN}/real:${PATH}"
  AssertStoppedBeforeArming 'event watcher exited before arming' real
  [ "$(grep 'qemu-agent-command' "${MOCK_DIR}/calls")" = "${pingCall}" ]
  [ "$(grep -c '^oc --request-timeout=60s get events ' "${MOCK_DIR}/calls")" -eq 1 ]
  # Running the bridge leaves no bytecode next to the shipped scripts.
  ((hadBytecode)) || [ ! -e "${hostDir}/__pycache__" ]
}

@test 'watcher arming: a transport failure of the real bridge stops the shipped watcher before the event watch' {
  # As above, but the mock `oc` refuses the bridge's guest-ping as a transport error: the watcher records the arming failure,
  # writes the evidence summary and never starts the pvpanic event watch.
  typeset hostDir="${REPO_ROOT}/src/scripts/host"
  typeset pingCall='oc -n synthetic-ns exec virt-launcher-synthetic -c compute -- virsh qemu-agent-command --timeout 10'
  pingCall+=' synthetic-ns_synthetic-vm {"execute": "guest-ping"}'
  [ -r "${hostDir}/bridge--host-guest.py" ]
  RunArm "${hostDir}" 0 PATH="${MOCK_BIN}/real:${PATH}" MOCK_PING_TRANSPORT=fail
  AssertStoppedBeforeArming 'bridge--host-guest.py ping failed before arming' real
  [ "$(grep 'qemu-agent-command' "${MOCK_DIR}/calls")" = "${pingCall}" ]
  [ "$(grep -c ' get events ' "${MOCK_DIR}/calls" || true)" -eq 0 ]
}
