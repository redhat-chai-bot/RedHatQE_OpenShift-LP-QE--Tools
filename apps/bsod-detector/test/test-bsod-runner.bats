#!/usr/bin/env bats
# Offline tests for src/scripts/bsod-pipeline/bsod-runner.sh. Every cluster, guest, virtctl and registry (skopeo)
# command is a local mock, runs use a cleared environment (no in-cluster or kubeconfig credentials) and stdin is not a
# terminal unless a test drives a pseudo-terminal. No VM is crashed and no cluster or guest is contacted.
# test/run-tests.sh runs it with the other suites; to run it alone:
#   bats apps/bsod-detector/test/test-bsod-runner.bats

load test-helper

setup() {
  setup_temp
  runner="$REPO_ROOT/src/scripts/bsod-pipeline/bsod-runner.sh"
  fixtures="$REPO_ROOT/test/fixtures"
  REAL_PYTHON="$(command -v python3)"
  mockBin="$BATS_TMPDIR/mockbin"
  callLog="$BATS_TMPDIR/calls.log"
  evidenceRoot="$BATS_TMPDIR/evidence"
  runStdin=/dev/null
  # The synthetic digest the skopeo mock reports for the recovery image, and the reference the runner builds from it.
  recoveryRef='quay.io/konveyor/oadp-vmfr-access:latest'
  mockDigest="sha256:$(printf 'c%.0s' {1..64})"
  defaultImage="${recoveryRef}@${mockDigest}"
  resolveCall="skopeo inspect --no-tags --format {{.Digest}} docker://${recoveryRef}"
  mkdir -p "$mockBin" "$evidenceRoot"
  : > "$callLog"
  runEnvArr=()
  MakeMocks
}

teardown() { teardown_temp; }

# External commands used by the runner and the base helpers. Unexpected calls fail loudly.
MakeMocks() {
  cat > "$mockBin/oc" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == --request-timeout=* ]]; then shift; else printf 'oc-no-request-timeout %s\n' "$*" >> "$CALL_LOG"; fi
printf 'oc %s\n' "$*" >> "$CALL_LOG"
[[ "${1:-}" == -n ]] && shift 2
case "$1 ${2:-}" in
  'get vm') cat "$FIXTURE_DIR/vm-manual.json" ;;
  'get vm/'*) [[ -z "${VM_STATUS_EXIT:-}" ]] || exit "$VM_STATUS_EXIT"; printf '%s' "${VM_STATUS:-Stopped}" ;;
  'get vmi'|'get vmi/'*) [[ -z "${VMI_HANG:-}" ]] || exec sleep 60; cat "$FIXTURE_DIR/vmi-running.json" ;;
  'get pod')
    if [[ "$*" == *'kubevirt.io/vm='* ]]; then cat "$FIXTURE_DIR/pods-running.json"; else printf '%s' "${PROBE_PHASE:-Succeeded}"; fi ;;
  'get pvc')
    case "$3" in
      fixture-memory) cat "$FIXTURE_DIR/pvc-memory-dump.json" ;;
      fixture-evidence-pvc) cat "$FIXTURE_DIR/pvc-evidence.json" ;;
      *) cat "$FIXTURE_DIR/pvc-rootdisk.json" ;;
    esac ;;
  'get storageclass') cat "$FIXTURE_DIR/storageclass.json" ;;
  'get volumesnapshotclass') cat "$FIXTURE_DIR/volumesnapshotclass.json" ;;
  'get events') exec sleep 30 ;;
  'auth can-i') echo yes ;;
  'api-resources '*) echo volumesnapshots.snapshot.storage.k8s.io ;;
  'apply -f') cat > /dev/null ;;
  'delete pod') exit 0 ;;
  'exec '*)
    if [[ "$*" == *'bash -o pipefail -xc'* ]]; then
      # The inline script reads the domain as $1, after an empty $0 placeholder.
      printf 'oc-patch-tail %q %q\n' "${@: -2:1}" "${@: -1}" >> "$CALL_LOG"
      exit "${PATCH_STATUS:-0}"
    fi
    if [[ "$*" == *'virsh dumpxml'* ]]; then
      [[ -z "${DUMPXML_STATUS:-}" ]] || { echo partial; exit "$DUMPXML_STATUS"; }
      cat "$FIXTURE_DIR/domain-rootdisk.fixture"; exit 0
    fi
    # bridge--host-guest.py ping from the real bsod-watcher.sh: an inert reply; any other agent command is refused below.
    if [[ "$*" == *' -c compute -- virsh qemu-agent-command --timeout '[0-9]*' {"execute": "guest-ping"}' ]]; then
      echo '{"return":{}}'; exit 0
    fi
    printf 'unexpected oc %s\n' "$*" >> "$CALL_LOG"; echo "unexpected oc: $*" >&2; exit 92 ;;
  *) printf 'unexpected oc %s\n' "$*" >> "$CALL_LOG"; echo "unexpected oc: $*" >&2; exit 92 ;;
esac
EOF
  cat > "$mockBin/virtctl" <<'EOF'
#!/usr/bin/env bash
printf 'virtctl %s\n' "$*" >> "$CALL_LOG"
[[ "$*" == 'memory-dump get --help' || "$*" == 'memory-dump download --help' ]] && exit 0
echo "unexpected virtctl: $*" >&2; exit 93
EOF
  cat > "$mockBin/guest-agent" <<'EOF'
#!/usr/bin/env bash
printf 'guest-agent %s\n' "$*" >> "$CALL_LOG"
printf 'guest-agent-env pod=%s domain=%s\n' "${BSOD_DET__POD__NAME:-}" "${BSOD_DET__DOMAIN__NAME:-}" >> "$CALL_LOG"
cleanState='{"memory":false,"minidumpCount":0}'
case "$1" in
  ping) echo '{}' ;;
  psfile)
    # The read-only validate-crash-settings.ps1 result preflight accepts; nothing is staged or changed.
    echo '{"script":"validate-crash-settings.ps1","action":"validated","ok":true,"matchesRecommended":true,"current":{"AutoReboot":0},"pageFile":{"adequate":true}}' ;;
  exec)
    if [[ "$*" == *Remove-Item* ]]; then [[ -z "${CLEAN_EXIT:-}" ]] || exit "$CLEAN_EXIT"; printf '%s\n' "${CLEAN_STATE:-$cleanState}"
    elif [[ "$*" == *notMyFault=* ]]; then
      printf '{"windows":true,"dumpParent":true,"notMyFault":%s}\n' "${GUEST_NMF:-true}"
    elif [[ "$*" == *MEMORY.DMP* ]]; then echo '[]'
    else echo "unexpected guest-agent exec: $*" >&2; exit 91
    fi ;;
  exec-crash)
    # The real command exits 0 when the guest disconnects, 124 while NotMyFault still runs, else its exit code.
    readyArr=("$EVIDENCE_ROOT"/*/watcher-ready)
    readyState=absent
    [[ ! -s "${readyArr[0]}" ]] || readyState=present
    printf 'guest-agent crash ready-file=%s\n' "$readyState" >> "$CALL_LOG"
    status="${CRASH_STATUS:-0}"
    ((status)) || touch "$CRASH_MARKER"
    exit "$status" ;;
  *) echo "unexpected guest-agent: $*" >&2; exit 91 ;;
esac
EOF
  # Registry lookup: records the call and prints SKOPEO_OUTPUT (default: the synthetic MOCK_DIGEST); it always shadows
  # any installed skopeo, so no registry is contacted.
  cat > "$mockBin/skopeo" <<'EOF'
#!/usr/bin/env bash
printf 'skopeo %s\n' "$*" >> "$CALL_LOG"
[[ -z "${SKOPEO_SLEEP:-}" ]] || exec sleep "$SKOPEO_SLEEP"
printf '%s\n' "${SKOPEO_OUTPUT-$MOCK_DIGEST}"
exit "${SKOPEO_STATUS:-0}"
EOF
  # Preflight downloads the guest agent installer only when the guest agent does not answer; no download is made here.
  cat > "$mockBin/curl" <<'EOF'
#!/usr/bin/env bash
printf 'blocked curl %s\n' "$*" >> "$CALL_LOG"
exit 97
EOF
  # Every python3 call runs the real interpreter; the two module probes earlier preflights ran are answered here.
  cat > "$mockBin/python3" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == -c && ( "${2:-}" == 'import Evtx.Evtx' || "${2:-}" == 'import volatility3' ) ]]; then exit 0; fi
exec "$REAL_PYTHON" "$@"
EOF
  chmod +x "$mockBin/oc" "$mockBin/virtctl" "$mockBin/guest-agent" "$mockBin/skopeo" "$mockBin/curl" "$mockBin/python3"
}

# Copies the runner into an isolated app tree whose host helpers are recording stubs.
MakeStubTree() {
  stubRunner="$BATS_TMPDIR/app/src/scripts/bsod-pipeline/bsod-runner.sh"
  typeset stubHost="$BATS_TMPDIR/app/src/scripts/host"
  mkdir -p "${stubRunner%/*}" "$stubHost"
  cp "$runner" "$stubRunner"
  cat > "$stubHost/preflight-rhov.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'preflight %s\n' "$*" >> "$CALL_LOG"
trap 'printf "preflight TERM\n" >> "$CALL_LOG"; exit 143' TERM
metadata=''; run=''
while (($#)); do
  case "$1" in
    --require-trigger) shift ;;
    --metadata) metadata="$2"; shift 2 ;;
    --run-id) run="$2"; shift 2 ;;
    *) shift 2 ;;
  esac
done
sleep "${PREFLIGHT_SLEEP:-0}"
status="${PREFLIGHT_STATUS:-0}"
((status == 0)) || exit "$status"
if [[ -n "${METADATA_RAW:-}" ]]; then printf '%s\n' "$METADATA_RAW" > "$metadata"; exit 0; fi
jq -n --arg run "$run" '{runId:$run,launcherPod:"launcher-pod",domain:"fixture-ns_fixture-vm"}' > "$metadata"
EOF
  cat > "$stubHost/bsod-watcher.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'watcher %s\n' "$*" >> "$CALL_LOG"
printf 'watcher-env armedTimeout=%s\n' "${BSOD_DET__TIMEOUT__ARMED-<unset>}" >> "$CALL_LOG"
sleepPid=''
trap '[[ -z "$sleepPid" ]] || kill "$sleepPid"; printf "watcher TERM\n" >> "$CALL_LOG"; exit 143' TERM
function Pause () { sleep "$1" & sleepPid=$!; wait "$sleepPid"; sleepPid=''; }
out=''; run=''; ready=''; isIntentional=0
while (($#)); do
  case "$1" in
    --intentional) isIntentional=1; shift ;;
    --out) out="$2"; shift 2 ;;
    --run-id) run="$2"; shift 2 ;;
    --ready-file) ready="$2"; shift 2 ;;
    *) shift 2 ;;
  esac
done
case "${WATCHER_MODE:-crash}" in
  exit-early) exit 3 ;;
  exit-zero) exit 0 ;;
  stale-ready) printf '%s\n' "other-run" > "$ready"; Pause 30; exit 9 ;;
esac
if ((isIntentional)); then
  # Arm late, so a crash injected without waiting for readiness is caught below.
  Pause 1
  [[ ! -e "$CRASH_MARKER" ]] || exit 8
fi
printf '%s\n' "$run" > "$ready.tmp"; mv -f "$ready.tmp" "$ready"
printf 'watcher ready\n' >> "$CALL_LOG"
if [[ "${WATCHER_MODE:-crash}" == hold ]]; then Pause 30; exit 9; fi
if ((isIntentional)); then
  for _ in {1..100}; do [[ -e "$CRASH_MARKER" ]] && break; Pause 0.2; done
  [[ -e "$CRASH_MARKER" ]] || exit 9
fi
jq -n --argjson ok "${SUMMARY_OK:-true}" --arg run "${SUMMARY_RUN:-$run}" '{ok:$ok,runId:$run}' > "$out/evidence-summary.json"
exit "${WATCHER_EXIT:-0}"
EOF
  chmod +x "$stubHost/preflight-rhov.sh" "$stubHost/bsod-watcher.sh"
}

# SetRunnerEnv: the cleared runner environment (mocks first on PATH, no cluster credentials) plus runEnvArr.
SetRunnerEnv() {
  runnerEnvArr=(PATH="$mockBin:$PATH" HOME="$BATS_TMPDIR" TMPDIR="$BATS_TMPDIR" KUBECONFIG="$BATS_TMPDIR/no-kubeconfig"
    REAL_PYTHON="$REAL_PYTHON" CALL_LOG="$callLog" FIXTURE_DIR="$fixtures" CRASH_MARKER="$BATS_TMPDIR/crashed" MOCK_DIGEST="$mockDigest"
    EVIDENCE_ROOT="$evidenceRoot" BSOD_DET__GUEST_AGENT__BIN="$mockBin/guest-agent" BSOD_DET__NAMESPACE=fixture-ns
    BSOD_DET__VM__NAME=fixture-vm BSOD_DET__EVIDENCE__DIR="$evidenceRoot" "${runEnvArr[@]}")
}

# RunRunner <runnerPath> [args...]: run with stdin from runStdin (default /dev/null, never a terminal).
RunRunner() {
  typeset runnerPath="$1"; shift
  SetRunnerEnv
  run env -i "${runnerEnvArr[@]}" bash "$runnerPath" "$@" 0< "$runStdin"
}

# StartRunner <runnerPath> [args...]: start in the background and set runnerPid. A plain `&` job would ignore SIGINT,
# so python3 restores the default SIGINT disposition before it executes the runner.
StartRunner() {
  SetRunnerEnv
  "$REAL_PYTHON" -I -c 'import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); os.execvp(sys.argv[1], sys.argv[1:])' \
    env -i "${runnerEnvArr[@]}" bash "$@" 0< /dev/null 1> "$BATS_TMPDIR/runner.out" 2>&1 &
  runnerPid=$!
}

# WaitForCall <ERE>: wait up to 20 seconds for a matching call-log line.
WaitForCall() {
  for _ in {1..200}; do grep -qE -- "$1" "$callLog" && return 0; sleep 0.1; done
  grep -E -- "$1" "$callLog"
}

# RunOnTerminal <answers> <runnerPath> [args...]: run on a pseudo-terminal that receives the typed answers.
RunOnTerminal() {
  typeset answers="$1"; shift
  [ -f "$BATS_TMPDIR/pty-driver.py" ] || cat > "$BATS_TMPDIR/pty-driver.py" <<'EOF'
import os, pty, select, signal, sys, time
answers, argv = sys.argv[1].encode(), sys.argv[2:]
pid, fd = pty.fork()
if pid == 0:
    os.execvp(argv[0], argv)
os.write(fd, answers)
out, deadline = bytearray(), time.monotonic() + 60
while time.monotonic() < deadline:
    if select.select([fd], [], [], 1)[0]:
        try:
            data = os.read(fd, 65536)
        except OSError:
            break
        if not data:
            break
        out += data
else:
    os.kill(pid, signal.SIGKILL)
sys.stdout.write(out.decode('utf-8', 'replace'))
sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
EOF
  SetRunnerEnv
  run "$REAL_PYTHON" -I "$BATS_TMPDIR/pty-driver.py" "$answers" env -i "${runnerEnvArr[@]}" bash "$@"
}

# ResetRun: forget the previous run's directories, crash marker and calls (keeps any storage identity marker).
ResetRun() {
  rm -rf "${evidenceRoot:?}"/*/ "$BATS_TMPDIR/crashed"
  : > "$callLog"
}

# RunId: the single run directory the runner created.
RunId() {
  typeset -a runDirArr=("$evidenceRoot"/*/)
  [ "${#runDirArr[@]}" -eq 1 ]
  [ -d "${runDirArr[0]}" ]
  basename "${runDirArr[0]}"
}

LineOf() { grep -nF -- "$1" "$callLog" | head -1 | cut -d: -f1; }

# RefuteCall <ERE>: fails when a call-log line matches, printing it; a bare `! grep` never fails a Bats test.
RefuteCall() {
  if grep -E -- "$1" "$callLog" 1>&2; then return 1; fi
  true
}

# AssertNoSideEffects: no helper, cluster or guest call and nothing created under the evidence root
# (the storage identity marker a test writes itself is allowed).
AssertNoSideEffects() {
  [ ! -s "$callLog" ]
  [ -z "$(find "$evidenceRoot" -mindepth 1 ! -name .bsod-storage-identity -print -quit)" ]
}

@test 'argument validation rejects ambiguous or unsafe invocations before any helper or cluster call' {
  MakeStubTree
  typeset -a caseArr=(
    '--mode intentional|watch is required::'
    '--mode needs a value::--mode'
    "unsupported mode 'bogus'::--mode bogus"
    'a crash type is required with --mode intentional::--mode intentional'
    "unsupported NotMyFault crash type '0x0a'::--mode intentional 0x0a"
    "unsupported NotMyFault crash type '0x00'::--mode intentional 0x00"
    "unsupported NotMyFault crash type '1'::--mode intentional 1"
    'unexpected argument: 0x02::--mode intentional 0x01 0x02'
    'a crash type is only valid with --mode intentional::--mode watch 0x01'
    'unknown option: --force::--force --mode watch'
  )
  typeset item='' message=''
  typeset -a argArr=()
  for item in "${caseArr[@]}"; do
    message="${item%%::*}"
    read -ra argArr <<< "${item#*::}"
    RunRunner "$stubRunner" "${argArr[@]}"
    [ "$status" -eq 2 ]
    [[ "$output" == *"$message"* ]]
    [[ "$output" == *'Usage:'* ]]
    AssertNoSideEffects
  done
}

@test 'help prints usage and exits zero without side effects' {
  MakeStubTree
  RunRunner "$stubRunner" --help
  [ "$status" -eq 0 ]
  [[ "$output" == *'bsod-runner.sh --mode intentional <crashType>'* ]]
  AssertNoSideEffects
}

@test 'piped input is never read as prompt answers: mode and crash type must be explicit' {
  MakeStubTree
  runStdin="$BATS_TMPDIR/answers"
  printf 'intentional\n0x01\n60\n' > "$runStdin"
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm)
  RunRunner "$stubRunner"
  [ "$status" -eq 2 ]; [[ "$output" == *'--mode intentional|watch is required'* ]]
  AssertNoSideEffects

  RunRunner "$stubRunner" --mode intentional
  [ "$status" -eq 2 ]; [[ "$output" == *'a crash type is required with --mode intentional'* ]]
  AssertNoSideEffects
}

@test 'target identity and intentional confirmation are required before any cluster call' {
  MakeStubTree
  typeset target=''
  for target in BSOD_DET__VM__NAME= BSOD_DET__NAMESPACE=; do
    runEnvArr=("$target" BSOD_DET__CONFIRM_TARGET=fixture-vm)
    RunRunner "$stubRunner" --mode intentional 0x01
    [ "$status" -eq 1 ]; [[ "$output" == *'BSOD_DET__VM__NAME and BSOD_DET__NAMESPACE must identify'* ]]
    AssertNoSideEffects
  done

  runEnvArr=()
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 1 ]
  [[ "$output" == *"BSOD_DET__CONFIRM_TARGET must be set to 'fixture-vm'"*"(got: '<unset>')"* ]]
  AssertNoSideEffects

  runEnvArr=(BSOD_DET__CONFIRM_TARGET=other-vm)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 1 ]; [[ "$output" == *"(got: 'other-vm')"* ]]
  AssertNoSideEffects
}

@test 'timeouts are validated before any cluster call' {
  MakeStubTree
  runEnvArr=(BSOD_DET__ARMED__TIMEOUT=60 BSOD_DET__READY__TIMEOUT=0)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *'must be positive integers'* ]]
  AssertNoSideEffects

  runEnvArr=(BSOD_DET__ARMED__TIMEOUT=60 BSOD_DET__PREFLIGHT__TIMEOUT=abc)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *'must be positive integers'* ]]
  AssertNoSideEffects

  runEnvArr=(BSOD_DET__ARMED__TIMEOUT=1h)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *'BSOD_DET__ARMED__TIMEOUT must be a positive integer'* ]]
  AssertNoSideEffects

  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm BSOD_DET__ARMED__TIMEOUT=0)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 1 ]; [[ "$output" == *'BSOD_DET__ARMED__TIMEOUT must be a positive integer'* ]]
  AssertNoSideEffects

  # The watcher would read BSOD_DET__TIMEOUT__ARMED first, so a caller's different value is refused, not replaced.
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm BSOD_DET__TIMEOUT__ARMED=7200)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 1 ]; [[ "$output" == *"BSOD_DET__TIMEOUT__ARMED ('7200') differs from the watcher deadline 3600s"* ]]
  AssertNoSideEffects
}

@test 'names and evidence settings are validated before the run directory or any call' {
  MakeStubTree
  ln -s "$evidenceRoot" "$BATS_TMPDIR/evidence-link"
  typeset item='' message='' mode=''
  typeset -a caseArr=(
    "intentional|BSOD_DET__VM__NAME=Fixture_VM|must identify the disposable RHOV test VM as Kubernetes DNS labels (got: 'fixture-ns/Fixture_VM')"
    'watch|BSOD_DET__NAMESPACE=../fixture-ns|must identify the disposable RHOV test VM as Kubernetes DNS labels'
    "watch|BSOD_DET__SNAPSHOT__CLASS=Fixture_Class|must be Kubernetes DNS labels (got: 'Fixture_Class', 'fixture-vm-memdump')"
    'intentional|BSOD_DET__MEMORY__DUMP_PVC=memdump/../x|BSOD_DET__SNAPSHOT__CLASS and BSOD_DET__MEMORY__DUMP_PVC must be'
    "watch|BSOD_EVIDENCE_VOLUME_KIND=bogus|BSOD_EVIDENCE_VOLUME_KIND must be pvc, network or csi"
    "intentional|BSOD_DET__EVIDENCE__STORAGE_ID=-unstable|a stable storage ID (got: 'pvc', '-unstable')"
    "intentional|BSOD_DET__EVIDENCE__DIR=$BATS_TMPDIR/missing|evidence mount must be an existing non-symlink directory"
    "watch|BSOD_DET__EVIDENCE__DIR=$BATS_TMPDIR/evidence-link|evidence mount must be an existing non-symlink directory"
    "watch|BSOD_DET__EVIDENCE__DIR=$BATS_TMPDIR/evidence-link//|evidence mount must be an existing non-symlink directory"
  )
  for item in "${caseArr[@]}"; do
    mode="${item%%|*}"; item="${item#*|}"; message="${item#*|}"
    runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm BSOD_DET__ARMED__TIMEOUT=60 "${item%%|*}")
    if [ "$mode" = intentional ]; then RunRunner "$stubRunner" --mode intentional 0x01; else RunRunner "$stubRunner" --mode watch; fi
    [ "$status" -eq 1 ]
    [[ "$output" == *"$message"* ]]
    AssertNoSideEffects
  done
  [ ! -e "$BATS_TMPDIR/missing" ]
}

@test 'intentional run requires NotMyFault, clears dumps, arms the watcher, then injects' {
  MakeStubTree
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm BSOD_DET__TIMEOUT__ARMED=3600)
  RunRunner "$stubRunner" --mode intentional 0x05
  [ "$status" -eq 0 ]
  [[ "$output" == *'evidence verified in'*'VM fixture-ns/fixture-vm left Stopped.'* ]]
  typeset runId=''; runId="$(RunId)"
  typeset outDir="$evidenceRoot/$runId"
  [[ "$runId" == *-intentional-* ]]
  [ "$(stat -c %a "$outDir")" = 700 ]
  typeset commonArgs="--ns fixture-ns --vm fixture-vm --out $outDir --metadata $outDir/recovery-metadata.json"
  commonArgs+=" --run-id $runId --evidence-mount $evidenceRoot --evidence-volume-kind pvc"
  commonArgs+=" --evidence-storage-id shared-bsod-evidence --snap-class ocs-storagecluster-rbdplugin-snapclass"
  commonArgs+=" --recovery-image $defaultImage --memory-dump-pvc fixture-vm-memdump"
  # Without an override the recovery image is resolved exactly once, before preflight, and preflight and the watcher
  # both receive that one pinned reference.
  [ "$(grep -c '^skopeo ' "$callLog")" -eq 1 ]; grep -qxF "$resolveCall" "$callLog"
  [ "$(LineOf 'skopeo ')" -lt "$(LineOf 'preflight ')" ]
  grep -qxF "preflight $commonArgs --require-trigger" "$callLog"
  grep -qxF "watcher $commonArgs --ready-file $outDir/watcher-ready --intentional" "$callLog"
  grep -qxF 'watcher-env armedTimeout=3600' "$callLog"
  grep -qxF "oc-patch-tail '' fixture-ns_fixture-vm" "$callLog"
  grep -qxF 'guest-agent exec-crash C:\Temp\nmf\notmyfaultc64.exe /accepteula /crash 0x05' "$callLog"
  grep -qxF 'guest-agent crash ready-file=present' "$callLog"
  grep -qxF 'guest-agent-env pod=launcher-pod domain=fixture-ns_fixture-vm' "$callLog"
  [ -s "$outDir/pre-bsod-domain.xml" ]; [ -s "$outDir/vmi-spec.json" ]
  [ "$(LineOf 'preflight ')" -lt "$(LineOf 'bash -o pipefail -xc')" ]
  [ "$(LineOf 'bash -o pipefail -xc')" -lt "$(LineOf 'Remove-Item')" ]
  [ "$(LineOf 'Remove-Item')" -lt "$(LineOf 'watcher ')" ]
  [ "$(LineOf 'watcher ready')" -lt "$(LineOf 'exec-crash')" ]
  grep -qxF 'oc -n fixture-ns get vm/fixture-vm -o jsonpath={.status.printableStatus}' "$callLog"
  [[ "$output" != *'watching passively'* ]]
  RefuteCall '^virtctl |^oc .*(delete|patch|start|stop)|^oc-no-request-timeout '
}

@test 'watch run neither requires NotMyFault nor clears dumps nor injects, and tolerates a failed domain patch' {
  MakeStubTree
  typeset image=''; image="registry.test/recovery@sha256:$(printf 'ab%.0s' {1..32})"
  runEnvArr=(BSOD_DET__ARMED__TIMEOUT=120 PATCH_STATUS=1 BSOD_DET__RECOVERY__IMAGE="$image" BSOD_DET__EVIDENCE__DIR="$evidenceRoot//")
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 0 ]
  [[ "$output" == *'watching passively; nothing is injected.'*'within 120s (BSOD_DET__ARMED__TIMEOUT).'* ]]
  [[ "$output" == *'evidence verified in'*'VM fixture-ns/fixture-vm left Stopped.'* ]]
  typeset runId=''; runId="$(RunId)"
  [[ "$runId" == *-watch-* ]]
  # A pinned override is used as given, without a registry lookup, by preflight and the watcher.
  grep -qE "^preflight .* --recovery-image $image --memory-dump-pvc fixture-vm-memdump\$" "$callLog"
  grep -qE "^watcher .* --recovery-image $image --memory-dump-pvc fixture-vm-memdump " "$callLog"
  grep -q "^watcher .* --ready-file $evidenceRoot/$runId/watcher-ready\$" "$callLog"
  grep -qF -- "--out $evidenceRoot/$runId --metadata $evidenceRoot/$runId/recovery-metadata.json" "$callLog"
  grep -qF -- "--evidence-mount $evidenceRoot --evidence-volume-kind" "$callLog"
  [ "$(grep -o -- '--recovery-image' <<< "$(grep '^watcher ' "$callLog")" | wc -l)" -eq 1 ]
  grep -qxF 'watcher-env armedTimeout=120' "$callLog"
  grep -qxF "oc-patch-tail '' fixture-ns_fixture-vm" "$callLog"
  RefuteCall 'require-trigger|--intentional|Remove-Item|exec-crash|^virtctl |^oc-no-request-timeout |^skopeo '
}

@test 'a failed, slow, unavailable or malformed recovery image lookup stops the run before any run directory or cluster call' {
  MakeStubTree
  typeset item='' message='' hex=''
  typeset -i started=0
  hex="$(printf 'd%.0s' {1..64})"
  typeset -a caseArr=(
    "SKOPEO_STATUS=1|cannot resolve ${recoveryRef} to a digest (status 1;"
    "SKOPEO_STATUS=127|cannot resolve ${recoveryRef} to a digest (status 127;"
    "SKOPEO_SLEEP=30|cannot resolve ${recoveryRef} to a digest (status 124; 124: BSOD_DET__RECOVERY__RESOLVE_TIMEOUT expired)"
    "SKOPEO_OUTPUT=|returned no valid digest (got: '')"
    "SKOPEO_OUTPUT=latest|returned no valid digest (got: 'latest')"
    "SKOPEO_OUTPUT=sha256:abc|returned no valid digest (got: 'sha256:abc')"
    "SKOPEO_OUTPUT=sha256:${hex}0|returned no valid digest"
    "SKOPEO_OUTPUT=sha256:${hex^^}|returned no valid digest"
    "SKOPEO_OUTPUT=sha256:${hex}"$'\n'"sha256:${hex}|returned no valid digest"
    "SKOPEO_OUTPUT=${recoveryRef}@sha256:${hex}|returned no valid digest"
  )
  for item in "${caseArr[@]}"; do
    message="${item#*|}"
    ResetRun
    runEnvArr=(BSOD_DET__ARMED__TIMEOUT=60 BSOD_DET__RECOVERY__RESOLVE_TIMEOUT=1 "${item%%|*}")
    started=SECONDS
    RunRunner "$stubRunner" --mode watch
    [ "$status" -eq 1 ]
    [[ "$output" == *"$message"* ]]
    # The 30-second lookup is cut off by the 1-second bound (plus at most the 5-second kill grace).
    [ "$((SECONDS - started))" -lt 15 ]
    # One lookup and nothing else: no preflight, cluster or guest call and no run directory; the unpinned tag is never used.
    [ "$(wc -l < "$callLog")" -eq 1 ]; grep -qxF "$resolveCall" "$callLog"
    [ -z "$(find "$evidenceRoot" -mindepth 1 -print -quit)" ]
  done
}

@test 'intentional mode also stops at a failed recovery image lookup, before any guest command' {
  MakeStubTree
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm SKOPEO_STATUS=1)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 1 ]; [[ "$output" == *"cannot resolve ${recoveryRef} to a digest"* ]]
  [ "$(wc -l < "$callLog")" -eq 1 ]; grep -qxF "$resolveCall" "$callLog"
  [ -z "$(find "$evidenceRoot" -mindepth 1 -print -quit)" ]
}

@test 'an unpinned or malformed explicit recovery image, or an invalid lookup bound, is refused without a lookup' {
  MakeStubTree
  typeset digest='' item=''
  digest="$(printf 'e%.0s' {1..64})"
  typeset -a caseArr=(
    "BSOD_DET__RECOVERY__IMAGE=${recoveryRef}|must be digest-pinned (IMAGE[:TAG]@sha256:<64 hex digits>) or unset (got: '${recoveryRef}')"
    'BSOD_DET__RECOVERY__IMAGE=registry.test/recovery@sha256:abc|BSOD_DET__RECOVERY__IMAGE must be digest-pinned'
    "BSOD_DET__RECOVERY__IMAGE=registry.test/recovery@sha256:${digest}-extra|BSOD_DET__RECOVERY__IMAGE must be digest-pinned"
    'BSOD_DET__RECOVERY__RESOLVE_TIMEOUT=0|BSOD_DET__RECOVERY__RESOLVE_TIMEOUT must be positive integers'
    'BSOD_DET__RECOVERY__RESOLVE_TIMEOUT=abc|BSOD_DET__RECOVERY__RESOLVE_TIMEOUT must be positive integers'
  )
  for item in "${caseArr[@]}"; do
    runEnvArr=(BSOD_DET__ARMED__TIMEOUT=60 "${item%%|*}")
    RunRunner "$stubRunner" --mode watch
    [ "$status" -eq 1 ]
    [[ "$output" == *"${item#*|}"* ]]
    # Refused before the lookup: no skopeo, helper, cluster or guest call and nothing under the evidence root.
    AssertNoSideEffects
  done
}

@test 'an empty BSOD_DET__RECOVERY__IMAGE resolves the default once; a pinned override with a tag is used as given' {
  MakeStubTree
  runEnvArr=(BSOD_DET__ARMED__TIMEOUT=60 BSOD_DET__RECOVERY__IMAGE=)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 0 ]
  [ "$(grep -c '^skopeo ' "$callLog")" -eq 1 ]; grep -qxF "$resolveCall" "$callLog"
  grep -qF -- "--recovery-image $defaultImage --memory-dump-pvc" <<< "$(grep '^preflight ' "$callLog")"
  grep -qF -- "--recovery-image $defaultImage --memory-dump-pvc" <<< "$(grep '^watcher ' "$callLog")"
  # The runner's trace of a watch run shows the resolved reference without its digest (resolution, preflight and watcher
  #   lines), while the helpers above receive the full reference.
  [[ "$output" != *"${mockDigest#sha256:}"* ]]
  [ "$(grep -cF "${recoveryRef}@sha256:<not traced>" <<< "$output")" -ge 3 ]
  # The lookup command itself is still traced.
  grep -qF "skopeo inspect --no-tags --format '{{.Digest}}' docker://${recoveryRef}" <<< "$output"

  ResetRun
  typeset image=''; image="registry.test/recovery:v1@sha256:$(printf 'f%.0s' {1..64})"
  runEnvArr=(BSOD_DET__ARMED__TIMEOUT=60 BSOD_DET__RECOVERY__IMAGE="$image")
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 0 ]
  grep -qF -- "--recovery-image $image --memory-dump-pvc" <<< "$(grep '^preflight ' "$callLog")"
  grep -qF -- "--recovery-image $image --memory-dump-pvc" <<< "$(grep '^watcher ' "$callLog")"
  RefuteCall '^skopeo '
  [[ "$output" != *"${image#*@sha256:}"* ]]
  [ "$(grep -cF 'registry.test/recovery:v1@sha256:<not traced>' <<< "$output")" -ge 3 ]
}

@test 'a piped watch run without BSOD_DET__ARMED__TIMEOUT uses 3600 seconds; overrides and errors are unchanged' {
  MakeStubTree
  typeset item=''
  # Unset, empty, or unset with piped input that must not be read as an answer: 3600 seconds, nothing prompted.
  printf '60\n' > "$BATS_TMPDIR/answers"
  for item in unset empty piped; do
    ResetRun
    runStdin=/dev/null; runEnvArr=()
    [ "$item" != empty ] || runEnvArr=(BSOD_DET__ARMED__TIMEOUT=)
    [ "$item" != piped ] || runStdin="$BATS_TMPDIR/answers"
    RunRunner "$stubRunner" --mode watch
    [ "$status" -eq 0 ]
    [[ "$output" != *'Watch timeout in seconds'* ]]
    [[ "$output" == *'within 3600s (BSOD_DET__ARMED__TIMEOUT).'* ]]
    grep -qxF 'watcher-env armedTimeout=3600' "$callLog"
  done
  runStdin=/dev/null

  # An explicit valid value is used as given.
  ResetRun
  runEnvArr=(BSOD_DET__ARMED__TIMEOUT=120)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 0 ]; grep -qxF 'watcher-env armedTimeout=120' "$callLog"

  # Invalid values are refused as before, before any helper or cluster call.
  for item in 1h 0 -5; do
    ResetRun
    runEnvArr=(BSOD_DET__ARMED__TIMEOUT="$item")
    RunRunner "$stubRunner" --mode watch
    [ "$status" -eq 1 ]; [[ "$output" == *'BSOD_DET__ARMED__TIMEOUT must be a positive integer'* ]]
    AssertNoSideEffects
  done

  # A caller's BSOD_DET__TIMEOUT__ARMED must still match the deadline, here the 3600-second default.
  ResetRun
  runEnvArr=(BSOD_DET__TIMEOUT__ARMED=7200)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *"BSOD_DET__TIMEOUT__ARMED ('7200') differs from the watcher deadline 3600s"* ]]
  AssertNoSideEffects
}

@test 'a watch run without BSOD_DET__EVIDENCE__DIR uses ~/bsod-evidence, created only after every check' {
  MakeStubTree
  typeset homeEvidence="$BATS_TMPDIR/bsod-evidence" item=''
  typeset -a runDirArr=()
  # A check that fails after the evidence check, or a failed recovery image lookup, leaves the default absent.
  runEnvArr=(BSOD_DET__EVIDENCE__DIR= BSOD_DET__ARMED__TIMEOUT=60 BSOD_DET__TIMEOUT__ARMED=7200)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *"BSOD_DET__TIMEOUT__ARMED ('7200') differs from the watcher deadline 60s"* ]]
  [ ! -e "$homeEvidence" ]; [ ! -s "$callLog" ]
  runEnvArr=(BSOD_DET__EVIDENCE__DIR= BSOD_DET__ARMED__TIMEOUT=60 SKOPEO_STATUS=1)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *"cannot resolve ${recoveryRef} to a digest"* ]]
  [ ! -e "$homeEvidence" ]

  # Missing: created (mode 0700) just before the run directory, and passed to preflight and the watcher.
  ResetRun
  runEnvArr=(BSOD_DET__EVIDENCE__DIR= BSOD_DET__ARMED__TIMEOUT=60)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 0 ]
  [ -d "$homeEvidence" ]; [ ! -L "$homeEvidence" ]; [ "$(stat -c %a "$homeEvidence")" = 700 ]
  runDirArr=("$homeEvidence"/*/); [ "${#runDirArr[@]}" -eq 1 ]; [ -d "${runDirArr[0]}" ]
  grep -qF -- "--evidence-mount $homeEvidence --evidence-volume-kind" <<< "$(grep '^preflight ' "$callLog")"
  grep -qF -- "--evidence-mount $homeEvidence --evidence-volume-kind" <<< "$(grep '^watcher ' "$callLog")"
  [ -z "$(find "$evidenceRoot" -mindepth 1 -print -quit)" ]

  # Existing: used as it is.
  ResetRun
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 0 ]
  runDirArr=("$homeEvidence"/*/); [ "${#runDirArr[@]}" -eq 2 ]; [ -d "${runDirArr[1]}" ]

  # A symlink at the default, live or dangling, is refused: never followed, replaced or created through.
  rm -rf "$homeEvidence"; ln -s "$evidenceRoot" "$homeEvidence"
  ResetRun
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *"evidence mount must be an existing non-symlink directory (BSOD_DET__EVIDENCE__DIR): $homeEvidence"* ]]
  [ -L "$homeEvidence" ]; [ -z "$(find "$evidenceRoot" -mindepth 1 -print -quit)" ]; [ ! -s "$callLog" ]
  rm "$homeEvidence"; ln -s "$BATS_TMPDIR/nowhere" "$homeEvidence"
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *'evidence mount must be an existing non-symlink directory'* ]]
  [ -L "$homeEvidence" ]; [ ! -e "$BATS_TMPDIR/nowhere" ]; [ ! -s "$callLog" ]
  # A regular file there is refused and left as it is.
  rm "$homeEvidence"; echo keep > "$homeEvidence"
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *'evidence mount must be an existing non-symlink directory'* ]]
  [ "$(<"$homeEvidence")" = keep ]; [ ! -s "$callLog" ]
  rm "$homeEvidence"

  # Only an absolute HOME gives a default; a HOME that does not exist stops the run when the default cannot be created.
  for item in 'HOME=' 'HOME=relative-home'; do
    runEnvArr=(BSOD_DET__EVIDENCE__DIR= BSOD_DET__ARMED__TIMEOUT=60 "$item")
    RunRunner "$stubRunner" --mode watch
    [ "$status" -eq 1 ]; [[ "$output" == *'watch mode needs an absolute HOME for its default evidence directory'* ]]
    [ ! -s "$callLog" ]
  done
  runEnvArr=(BSOD_DET__EVIDENCE__DIR= BSOD_DET__ARMED__TIMEOUT=60 HOME="$BATS_TMPDIR/no-home")
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *"cannot create the default evidence directory $BATS_TMPDIR/no-home/bsod-evidence"* ]]
  [ ! -e "$BATS_TMPDIR/no-home" ]; RefuteCall '^preflight |^watcher |^oc '
  ResetRun

  # An explicit BSOD_DET__EVIDENCE__DIR is never created.
  runEnvArr=(BSOD_DET__EVIDENCE__DIR="$BATS_TMPDIR/missing-override" BSOD_DET__ARMED__TIMEOUT=60)
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 1 ]; [[ "$output" == *'evidence mount must be an existing non-symlink directory'* ]]
  [ ! -e "$BATS_TMPDIR/missing-override" ]; [ ! -e "$homeEvidence" ]; [ ! -s "$callLog" ]
}

@test 'failures before arming stop the run without starting the watcher' {
  MakeStubTree
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm PREFLIGHT_STATUS=4)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 4 ]; [[ "$output" == *'preflight failed with status 4'* ]]
  grep -q '^preflight ' "$callLog"
  RefuteCall '^oc |^guest-agent |^watcher '

  ResetRun
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm PREFLIGHT_SLEEP=20 BSOD_DET__PREFLIGHT__TIMEOUT=1)
  typeset -i started=SECONDS
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 124 ]; [ "$((SECONDS - started))" -lt 10 ]
  [[ "$output" == *'preflight failed with status 124 (124: BSOD_DET__PREFLIGHT__TIMEOUT expired)'* ]]
  grep -qx 'preflight TERM' "$callLog"
  RefuteCall '^oc |^guest-agent |^watcher '

  typeset metadata=''
  for metadata in '{"launcherPod":"launcher-pod"}' '{"launcherPod":"","domain":"fixture-ns_fixture-vm"}' \
      '{"launcherPod":null,"domain":"fixture-ns_fixture-vm"}' 'not-json'; do
    ResetRun
    runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm METADATA_RAW="$metadata")
    RunRunner "$stubRunner" --mode intentional 0x01
    [ "$status" -eq 1 ]; [[ "$output" == *'preflight metadata does not name the launcher Pod and domain'* ]]
    RefuteCall '^oc |^guest-agent |^watcher '
  done

  typeset cleanState=''
  for cleanState in '{"memory":true,"minidumpCount":0}' '{"memory":false,"minidumpCount":2}' 'not-json'; do
    ResetRun
    runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm CLEAN_STATE="$cleanState")
    RunRunner "$stubRunner" --mode intentional 0x01
    [ "$status" -eq 1 ]; [[ "$output" == *'guest dump cleanup could not be proven'* ]]
    RefuteCall '^watcher |exec-crash'
  done

  ResetRun
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm CLEAN_EXIT=6)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 6 ]; [[ "$output" == *'guest dump cleanup command failed or timed out'* ]]
  RefuteCall '^watcher |exec-crash'
}

@test 'watcher readiness failures stop the run and never inject' {
  MakeStubTree
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm WATCHER_MODE=exit-early)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 3 ]; [[ "$output" == *'watcher exited (status 3) before publishing readiness'* ]]
  RefuteCall 'exec-crash'

  ResetRun
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm WATCHER_MODE=exit-zero)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 1 ]; [[ "$output" == *'watcher exited (status 0) before publishing readiness'* ]]
  RefuteCall 'exec-crash'

  ResetRun
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm WATCHER_MODE=stale-ready BSOD_DET__READY__TIMEOUT=2)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 1 ]; [[ "$output" == *'watcher readiness timed out after 2s'* ]]
  grep -qx 'watcher TERM' "$callLog"
  RefuteCall 'exec-crash'
}

@test 'post-arm failures: crash command, watcher status, current-run summary and VM state are enforced' {
  MakeStubTree
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm CRASH_STATUS=5)
  RunRunner "$stubRunner" --mode intentional 0x01
  [ "$status" -eq 5 ]; [[ "$output" == *'intentional guest crash command exited nonzero'* ]]
  grep -qx 'watcher TERM' "$callLog"

  typeset item=''
  for item in 'WATCHER_EXIT=6|6|watcher/recovery pipeline failed with status 6' \
      'SUMMARY_OK=false|1|current-run evidence summary is absent or reports failure' \
      'SUMMARY_RUN=other-run|1|current-run evidence summary is absent or reports failure' \
      "VM_STATUS=Running|1|VM fixture-ns/fixture-vm is 'Running' after extraction, expected Stopped" \
      'VM_STATUS_EXIT=7|1|cannot read the status of VM fixture-ns/fixture-vm after extraction'; do
    ResetRun
    runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm "${item%%|*}")
    RunRunner "$stubRunner" --mode intentional 0x01
    item="${item#*|}"
    [ "$status" -eq "${item%%|*}" ]
    [[ "$output" == *"${item#*|}"* ]]
  done
}

@test 'INT or TERM while the watcher is armed exits 130 or 143 and stops the watcher' {
  MakeStubTree
  typeset item='' signal=''
  typeset -i rc=0 started=0
  for item in INT:130 TERM:143; do
    signal="${item%%:*}"
    ResetRun
    runEnvArr=(BSOD_DET__ARMED__TIMEOUT=60 WATCHER_MODE=hold)
    StartRunner "$stubRunner" --mode watch
    started=SECONDS; rc=0
    WaitForCall '^watcher ready$'
    kill -s "$signal" "$runnerPid"
    wait "$runnerPid" || rc=$?
    [ "$rc" -eq "${item#*:}" ]; [ "$((SECONDS - started))" -lt 20 ]
    grep -qx 'watcher TERM' "$callLog"
    RefuteCall 'get vm/|exec-crash'
  done
}

@test 'INT or TERM during preflight stops preflight at once and never arms the watcher' {
  MakeStubTree
  typeset item='' signal=''
  typeset -i rc=0 started=0
  for item in INT:130 TERM:143; do
    signal="${item%%:*}"
    ResetRun
    runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm PREFLIGHT_SLEEP=60)
    StartRunner "$stubRunner" --mode intentional 0x01
    started=SECONDS; rc=0
    WaitForCall '^preflight '
    kill -s "$signal" "$runnerPid"
    wait "$runnerPid" || rc=$?
    [ "$rc" -eq "${item#*:}" ]; [ "$((SECONDS - started))" -lt 15 ]
    grep -qx 'preflight TERM' "$callLog"
    RefuteCall '^oc |^guest-agent |^watcher '
  done
}

@test 'failed or hung pre-crash copies are dropped without stopping the run' {
  MakeStubTree
  runEnvArr=(BSOD_DET__ARMED__TIMEOUT=60 DUMPXML_STATUS=1 VMI_HANG=1)
  typeset -i started=SECONDS
  RunRunner "$stubRunner" --mode watch
  [ "$status" -eq 0 ]
  # The hung `oc get vmi/` ends at its hard local deadline (10 s request timeout + 5 s).
  [ "$((SECONDS - started))" -ge 14 ]; [ "$((SECONDS - started))" -lt 40 ]
  typeset outDir=''; outDir="$evidenceRoot/$(RunId)"
  [ ! -e "$outDir/pre-bsod-domain.xml" ]; [ ! -e "$outDir/vmi-spec.json" ]
  grep -q '^watcher ready$' "$callLog"
}

@test 'on a terminal only the mode is prompted for; a watch run without BSOD_DET__ARMED__TIMEOUT uses 3600 seconds' {
  MakeStubTree
  RunOnTerminal $'watch\n' "$stubRunner"
  [ "$status" -eq 0 ]
  [[ "$output" == *'Mode (intentional|watch): '* ]]
  [[ "$output" != *'Watch timeout in seconds'* ]]
  grep -qxF 'watcher-env armedTimeout=3600' "$callLog"
  [[ "$(RunId)" == *-watch-* ]]
  RefuteCall 'Remove-Item|exec-crash'
}

@test 'on a terminal an empty crash type stops the run' {
  MakeStubTree
  runEnvArr=(BSOD_DET__CONFIRM_TARGET=fixture-vm)
  RunOnTerminal $'\n' "$stubRunner" --mode intentional
  [ "$status" -eq 2 ]
  [[ "$output" == *'NotMyFault crash type (0x01 - 0x09): '* ]]
  [[ "$output" == *'a crash type is required with --mode intentional'* ]]
  AssertNoSideEffects
}

# The remaining tests run the runner in place against the real preflight-rhov.sh and bsod-watcher.sh. Preflight and the
# runner's intentional-mode commands use the guest-agent mock (BSOD_DET__GUEST_AGENT__BIN); the watcher runs the real
# bridge--host-guest.py, whose guest-ping only the mock `oc` answers.
UseRealHelpers() {
  echo fixture-evidence-pvc > "$evidenceRoot/.bsod-storage-identity"
  runEnvArr=(BSOD_DET__EVIDENCE__STORAGE_ID=fixture-evidence-pvc BSOD_DET__MEMORY__DUMP_PVC=fixture-memory
    BSOD_DET__SNAPSHOT__CLASS=fixture-snapshot-class "$@")
}

# AssertWatcherHandoff <outDir>: the real watcher read preflight's metadata, pinged through the real bridge only with
# guest-ping on the launcher Pod and <ns>_<vm> domain that preflight recorded, and published this run's readiness. Only
# the bridge's agent command runs `oc` without --request-timeout (the bridge bounds it with virsh --timeout and a
# process timeout).
AssertWatcherHandoff() {
  typeset outDir="$1" pod='' domain='' ping=''
  pod="$(jq -r .launcherPod "$outDir/recovery-metadata.json")"; domain="$(jq -r .domain "$outDir/recovery-metadata.json")"
  [ "$pod" = virt-launcher-fixture-vm-current ]; [ "$domain" = fixture-ns_fixture-vm ]
  ping="oc -n fixture-ns exec $pod -c compute -- virsh qemu-agent-command --timeout 10 $domain {\"execute\": \"guest-ping\"}"
  grep -qxF "$ping" "$callLog"
  [ -z "$(grep '^oc .* virsh qemu-agent-command ' "$callLog" | grep -vxF "$ping")" ]
  [ -z "$(grep '^oc-no-request-timeout ' "$callLog" | grep -v " exec $pod -c compute -- virsh qemu-agent-command ")" ]
  [ "$(<"$outDir/watcher-ready")" = "$(basename "$outDir")" ]
  grep -q 'bridge--host-guest.py ping and event watch healthy; watcher armed' "$outDir/watcher.log"
  RefuteCall '^unexpected oc |^blocked '
}

@test 'real helpers: intentional run passes preflight, arms bsod-watcher.sh, injects and propagates the watcher result' {
  UseRealHelpers BSOD_DET__CONFIRM_TARGET=fixture-vm BSOD_DET__ARMED__TIMEOUT=3
  RunRunner "$runner" --mode intentional 0x03
  [ "$status" -eq 1 ]
  [[ "$output" == *'watcher/recovery pipeline failed with status 1'* ]]
  typeset runId=''; runId="$(RunId)"
  typeset outDir="$evidenceRoot/$runId"
  [ "$(jq -r .runId "$outDir/recovery-metadata.json")" = "$runId" ]
  [ "$(jq -r .recoveryImage "$outDir/recovery-metadata.json")" = "$defaultImage" ]
  [ "$(<"$outDir/watcher-ready")" = "$runId" ]
  grep -qxF "oc-patch-tail '' fixture-ns_fixture-vm" "$callLog"
  grep -qxF 'guest-agent exec-crash C:\Temp\nmf\notmyfaultc64.exe /accepteula /crash 0x03' "$callLog"
  grep -qxF 'guest-agent crash ready-file=present' "$callLog"
  [ "$(LineOf 'Remove-Item')" -lt "$(LineOf 'exec-crash')" ]
  AssertWatcherHandoff "$outDir"
  [ "$(LineOf 'qemu-agent-command')" -lt "$(LineOf 'exec-crash')" ]
  [[ "$output" != *'--no-restart is deprecated'* ]]
  jq -e --arg run "$runId" '.runId == $run and .mode == "intentional-rhov" and .ok == false' "$outDir/evidence-summary.json"
  grep -q 'armed observation phase exceeded 3s without a crash' "$outDir/stage-errors.jsonl"
  RefuteCall '^virtctl (stop|start)|^oc .*delete (pvc|dv|vm|vmi)'
}

@test 'real helpers: intentional preflight fails closed without NotMyFault; an undigested image stops the run first' {
  UseRealHelpers BSOD_DET__CONFIRM_TARGET=fixture-vm BSOD_DET__ARMED__TIMEOUT=3 GUEST_NMF=false
  RunRunner "$runner" --mode intentional 0x01
  [ "$status" -eq 1 ]; [[ "$output" == *'reviewed NotMyFault binary is missing'* ]]
  RefuteCall 'bash -o pipefail -xc|Remove-Item|exec-crash'
  [ ! -e "$evidenceRoot/$(RunId)/watcher.log" ]

  ResetRun
  UseRealHelpers BSOD_DET__CONFIRM_TARGET=fixture-vm BSOD_DET__RECOVERY__IMAGE="$recoveryRef"
  RunRunner "$runner" --mode intentional 0x01
  [ "$status" -eq 1 ]; [[ "$output" == *'BSOD_DET__RECOVERY__IMAGE must be digest-pinned'* ]]
  AssertNoSideEffects
}

@test 'real helpers: watch run does not require NotMyFault and arms bsod-watcher.sh in natural mode' {
  # A non-canonical evidence path: preflight records the resolved output directory, which the watcher must accept.
  UseRealHelpers BSOD_DET__ARMED__TIMEOUT=3 GUEST_NMF=false BSOD_DET__EVIDENCE__DIR="$evidenceRoot/../${evidenceRoot##*/}"
  RunRunner "$runner" --mode watch
  [ "$status" -eq 1 ]
  [[ "$output" == *'watcher/recovery pipeline failed with status 1'* ]]
  typeset runId=''; runId="$(RunId)"
  [ "$(jq -r .outputDir "$evidenceRoot/$runId/recovery-metadata.json")" = "$(realpath "$evidenceRoot")/$runId" ]
  AssertWatcherHandoff "$evidenceRoot/$runId"
  jq -e --arg run "$runId" '.runId == $run and .mode == "natural-rhov"' "$evidenceRoot/$runId/evidence-summary.json"
  grep -q 'armed observation phase exceeded 3s without a crash' "$evidenceRoot/$runId/stage-errors.jsonl"
  RefuteCall 'Remove-Item|exec-crash|^virtctl (stop|start)'
}

@test 'real helpers: TERM during preflight stops it at once and preflight deletes its probe Pod' {
  UseRealHelpers BSOD_DET__ARMED__TIMEOUT=60 PROBE_PHASE=Pending
  StartRunner "$runner" --mode watch
  typeset -i rc=0
  WaitForCall '^oc get pod bsod-probe-'
  typeset -i started=SECONDS
  kill -TERM "$runnerPid"
  wait "$runnerPid" || rc=$?
  [ "$rc" -eq 143 ]; [ "$((SECONDS - started))" -lt 15 ]
  grep -qE '^oc delete pod bsod-probe-[a-z0-9-]+ -n fixture-ns --ignore-not-found' "$callLog"
  RefuteCall 'ping|Remove-Item|exec-crash|^virtctl (stop|start)'
}
