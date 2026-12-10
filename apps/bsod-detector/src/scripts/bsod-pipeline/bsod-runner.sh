#!/usr/bin/env bash
typeset useMsg=''; read -rd '' useMsg 0<<'useMsg-EOF'
RHOV BSOD pipeline for an explicitly disposable test VM:
preflight -> [intentional: clear old dumps] -> watcher armed -> [intentional: inject] -> offline extraction.
The watcher (../host/bsod-watcher.sh) never restarts the VM, so a successful run leaves it Stopped. This script never starts it.

Usage:
    bsod-runner.sh --mode intentional <crashType>
    bsod-runner.sh --mode watch

Where:
    --mode      intentional  Crash the VM on purpose with NotMyFault <crashType>. Preflight requires
                             C:\Temp\nmf\notmyfaultc64.exe on the guest; this script does not stage it.
                watch        Passive: wait for a crash that happens on its own. Nothing is injected,
                             NotMyFault is not required and existing guest crash dumps are not deleted.
                Prompted for when omitted on a terminal. Required otherwise.
    crashType   NotMyFault crash type, 0x01 - 0x09. Intentional mode only, no default.

Environment:
    BSOD_DET__NAMESPACE, BSOD_DET__VM__NAME  Target VM (required, Kubernetes DNS labels).
    BSOD_DET__CONFIRM_TARGET                 Must equal BSOD_DET__VM__NAME (intentional mode only).
    BSOD_DET__ARMED__TIMEOUT                 Watcher deadline in seconds. Watch mode: prompted for on a terminal
                                             (Enter: 3600), required otherwise. Intentional mode: default 3600.
                                             Passed to the watcher as BSOD_DET__TIMEOUT__ARMED; a different
                                             BSOD_DET__TIMEOUT__ARMED is refused.
    BSOD_DET__EVIDENCE__DIR                  Existing evidence directory, not a symlink. Default: ${HOME}/bsod-evidence in watch
                                             mode (created, mode 0700, when missing), /mnt/persistent-bsod-evidence in
                                             intentional mode.
    BSOD_DET__RECOVERY__IMAGE                Recovery image, digest-pinned (IMAGE[:TAG]@sha256:DIGEST) as preflight requires;
                                             used as given. When unset or empty, quay.io/konveyor/oadp-vmfr-access:latest is
                                             resolved once per run with `skopeo inspect` to its current digest, and the
                                             run stops if that lookup fails or returns no valid digest.
    BSOD_EVIDENCE_VOLUME_KIND, BSOD_DET__EVIDENCE__STORAGE_ID, BSOD_DET__MEMORY__DUMP_PVC, BSOD_DET__SNAPSHOT__CLASS,
    BSOD_DET__READY__TIMEOUT (300), BSOD_DET__PREFLIGHT__TIMEOUT (1800),
    BSOD_DET__RECOVERY__RESOLVE_TIMEOUT (60)  Optional overrides.
    BSOD_DET__GUEST_AGENT__BIN               Optional guest-agent.py replacement, also read by preflight. Intentional
                                             mode needs its exec-crash, which bridge--host-guest.py does not provide.
    The watcher's other settings still apply. See README.md next to this script.
useMsg-EOF
set -euxo pipefail; shopt -s inherit_errexit
umask 077

typeset scrDir=''; scrDir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
typeset scrName="${BASH_SOURCE[0]##*/}"; scrName="${scrName%.sh}"
typeset hostDir="${scrDir}/../host"
typeset mode='' crashType='' preflightPid='' watcherPid=''
typeset -i isIntentional=0 es=0
typeset vm="${BSOD_DET__VM__NAME:-}" ns="${BSOD_DET__NAMESPACE:-}"
typeset armedTimeout="${BSOD_DET__ARMED__TIMEOUT:-}"
# The default depends on the mode and is set once the mode is known.
typeset evidenceRoot="${BSOD_DET__EVIDENCE__DIR:-}"
typeset -i isEvidenceCreatable=0 isEvidenceMissing=0
typeset evidenceKind="${BSOD_EVIDENCE_VOLUME_KIND:-pvc}"
typeset evidenceId="${BSOD_DET__EVIDENCE__STORAGE_ID:-shared-bsod-evidence}"
typeset memoryPvc="${BSOD_DET__MEMORY__DUMP_PVC:-${vm}-memdump}"
typeset snapClass="${BSOD_DET__SNAPSHOT__CLASS:-ocs-storagecluster-rbdplugin-snapclass}"
# The trusted recovery image repository's tag that is resolved to a digest below when BSOD_DET__RECOVERY__IMAGE is unset.
typeset recoveryRef='quay.io/konveyor/oadp-vmfr-access:latest'
# Read from BSOD_DET__RECOVERY__IMAGE once the mode is known; see the trace note below.
typeset recoveryImage='' recoveryTraced=''
typeset readyTimeout="${BSOD_DET__READY__TIMEOUT:-300}"
typeset preflightTimeout="${BSOD_DET__PREFLIGHT__TIMEOUT:-1800}"
typeset resolveTimeout="${BSOD_DET__RECOVERY__RESOLVE_TIMEOUT:-60}"
typeset nmfGuest='C:\Temp\nmf\notmyfaultc64.exe'
# Same patterns preflight-rhov.sh enforces (ValidName, evidence storage ID, positive integer values).
typeset dnsLabelRe='^[a-z0-9]([-a-z0-9]*[a-z0-9])?$' evidenceIdRe='^[A-Za-z0-9][A-Za-z0-9._:/-]+$' posIntRe='^[1-9][0-9]*$'
# Intentional-mode guest commands only; the watcher reaches the guest through ../host/bridge--host-guest.py.
typeset -a guestAgentArr=(python3 "${hostDir}/guest-agent.py")
[ -z "${BSOD_DET__GUEST_AGENT__BIN:-}" ] || guestAgentArr=("${BSOD_DET__GUEST_AGENT__BIN}")
typeset -a timeoutArr=(timeout --signal=TERM --kill-after=5)

# `set +x` keeps xtrace from printing the usage text a second time.
function Usage () { set +x; echo "${scrName}: ${1:?}" 1>&2; echo "${useMsg}" 1>&2; exit 2; }
function Die () { echo "${scrName}: ERROR: ${1:?}" 1>&2; exit "${2:-1}"; }
function RunTimed () { typeset sec="${1:?}"; shift; "${timeoutArr[@]}" "${sec}" "$@"; }
# oc in the target namespace: API request timeout <sec>, plus a hard local deadline 5 seconds later.
function Oc () { typeset sec="${1:?}"; shift; RunTimed "$((sec + 5))" oc --request-timeout="${sec}s" -n "${ns}" "$@"; }

# Asks a still-running preflight or watcher to stop and waits for it. Each removes only its own temporary state
# (preflight its probe Pod; the watcher finishes its current step first) and never deletes evidence.
function Cleanup () {
    typeset pid=''
    for pid in "${preflightPid}" "${watcherPid}"; do
        [ -z "${pid}" ] || { kill "${pid}" || true; wait "${pid}" || true; }
    done

    true
}
trap Cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

while (($#)); do
    case "${1}" in
      (--mode)      (($# >= 2)) || Usage '--mode needs a value'; mode="${2}"; shift 2;;
      (-h|--help)   set +x; echo "${useMsg}"; exit 0;;
      (-*)          Usage "unknown option: ${1}";;
      (*)
        [ -z "${crashType}" ] || Usage "unexpected argument: ${1}"
        crashType="${1}"; shift
        ;;
    esac
done

# Ask only on a terminal. A non-interactive caller must choose, so nothing is ever injected by default.
[ -n "${mode}" ] || ! [ -t 0 ] || read -rp 'Mode (intentional|watch): ' mode || true
case "${mode}" in
  (intentional)
    [ -n "${crashType}" ] || ! [ -t 0 ] || read -rp 'NotMyFault crash type (0x01 - 0x09): ' crashType || true
    case "${crashType}" in
      (0x0[1-9]) ;;
      ('') Usage 'a crash type is required with --mode intentional (no default: it crashes the VM)';;
      (*)  Usage "unsupported NotMyFault crash type '${crashType}' (supported: 0x01 - 0x09)";;
    esac
    isIntentional=1
    ;;
  (watch) [ -z "${crashType}" ] || Usage 'a crash type is only valid with --mode intentional';;
  ('')    Usage '--mode intentional|watch is required';;
  (*)     Usage "unsupported mode '${mode}' (supported: intentional, watch)";;
esac

# A watch run defaults to a directory in the operator's home, which it may create (below, just before the run directory);
# intentional mode keeps its evidence mount. An explicit BSOD_DET__EVIDENCE__DIR is never created.
if [ -z "${evidenceRoot}" ]; then
    if ((isIntentional)); then
        evidenceRoot='/mnt/persistent-bsod-evidence'
    else
        # Only an absolute HOME gives a predictable default; an unset, empty or relative one stops the run.
        [[ "${HOME:-}" == /* ]] ||
            Die "watch mode needs an absolute HOME for its default evidence directory, or set BSOD_DET__EVIDENCE__DIR (got HOME: '${HOME:-}')"
        evidenceRoot="${HOME%/}/bsod-evidence"; isEvidenceCreatable=1
    fi
fi
# Without trailing slashes, the symlink test below checks the link itself rather than its target.
while [[ "${evidenceRoot}" == ?*/ ]]; do evidenceRoot="${evidenceRoot%/}"; done

# Everything below up to `mkdir` fails closed before any file, cluster or guest change.
[[ "${vm}" =~ ${dnsLabelRe} && "${ns}" =~ ${dnsLabelRe} ]] ||
    Die "BSOD_DET__VM__NAME and BSOD_DET__NAMESPACE must identify the disposable RHOV test VM as Kubernetes DNS labels (got: '${ns}/${vm}')"
[[ "${readyTimeout}" =~ ${posIntRe} && "${preflightTimeout}" =~ ${posIntRe} && "${resolveTimeout}" =~ ${posIntRe} ]] ||
    Die 'BSOD_DET__READY__TIMEOUT, BSOD_DET__PREFLIGHT__TIMEOUT and BSOD_DET__RECOVERY__RESOLVE_TIMEOUT must be positive integers'
# Trace note: a watch run keeps the recovery image digest out of the shell trace. The few statements that carry the
# image run with xtrace off, and digest-free `:` lines (recoveryTraced) stand in for them. Error messages, the
# reference preflight and the watcher receive and the recorded metadata keep the full digest; intentional mode traces
# these statements as before.
((isIntentional)) || set +x
recoveryImage="${BSOD_DET__RECOVERY__IMAGE:-}"
# An explicit image is used as given, without a lookup, so it must already be pinned.
[ -z "${recoveryImage}" ] || [[ "${recoveryImage}" =~ @sha256:[0-9a-fA-F]{64}$ ]] ||
    Die "BSOD_DET__RECOVERY__IMAGE must be digest-pinned (IMAGE[:TAG]@sha256:<64 hex digits>) or unset (got: '${recoveryImage}')"
((isIntentional)) || set -x
[[ "${snapClass}" =~ ${dnsLabelRe} && "${memoryPvc}" =~ ${dnsLabelRe} ]] ||
    Die "BSOD_DET__SNAPSHOT__CLASS and BSOD_DET__MEMORY__DUMP_PVC must be Kubernetes DNS labels (got: '${snapClass}', '${memoryPvc}')"
[[ "${evidenceKind}" =~ ^(pvc|network|csi)$ && "${evidenceId}" =~ ${evidenceIdRe} ]] ||
    Die "BSOD_EVIDENCE_VOLUME_KIND must be pvc, network or csi and BSOD_DET__EVIDENCE__STORAGE_ID a stable storage ID (got: '${evidenceKind}', '${evidenceId}')"
# Only the watch-mode default may be absent (nothing at all there, not even a dangling symlink).
if ((isEvidenceCreatable)) && [[ ! -e "${evidenceRoot}" && ! -L "${evidenceRoot}" ]]; then
    isEvidenceMissing=1
else
    [[ -d "${evidenceRoot}" && ! -L "${evidenceRoot}" ]] ||
        Die "evidence mount must be an existing non-symlink directory (BSOD_DET__EVIDENCE__DIR): ${evidenceRoot}"
fi
if ((isIntentional)); then
    # The target location is not authorization: the operator must name the VM again.
    [ "${BSOD_DET__CONFIRM_TARGET:-}" = "${vm}" ] ||
        Die "BSOD_DET__CONFIRM_TARGET must be set to '${vm}' to authorize crashing this VM (got: '${BSOD_DET__CONFIRM_TARGET:-<unset>}')"
elif [ -z "${armedTimeout}" ]; then
    # A natural crash may never happen, so an unattended watch never waits for an implied period.
    [ -t 0 ] || Die 'watch mode without a terminal requires BSOD_DET__ARMED__TIMEOUT to be set explicitly'
    read -rp 'Watch timeout in seconds (press Enter for default 3600s = 1 hour): ' armedTimeout ||
        Die 'no watch timeout was entered (input ended)'
fi
# Validated here because the watcher rejects a bad deadline only after preflight, the domain patch and the dump cleanup.
armedTimeout="${armedTimeout:-3600}"
[[ "${armedTimeout}" =~ ${posIntRe} ]] || Die 'BSOD_DET__ARMED__TIMEOUT must be a positive integer'
# The watcher gets this deadline as BSOD_DET__TIMEOUT__ARMED (see below), so a caller's different value of that name is refused
# instead of being replaced silently.
[ -z "${BSOD_DET__TIMEOUT__ARMED:-}" ] || [ "${BSOD_DET__TIMEOUT__ARMED}" = "${armedTimeout}" ] ||
    Die "BSOD_DET__TIMEOUT__ARMED ('${BSOD_DET__TIMEOUT__ARMED}') differs from the watcher deadline ${armedTimeout}s; unset it or set BSOD_DET__ARMED__TIMEOUT"
# Without an explicit image, the trusted repository's :latest tag is resolved once, here, and that exact pinned reference
# goes to preflight and the watcher. A failed, timed-out or malformed lookup stops the run; there is no fallback to the
# unpinned tag. skopeo uses its own registry configuration and certificate verification.
((isIntentional)) || set +x
if [ -z "${recoveryImage}" ]; then
    typeset recoveryDigest='' pinHint='or set BSOD_DET__RECOVERY__IMAGE to a digest-pinned image'
    # The lookup command is traced inside its subshell; its result, the digest, is not.
    recoveryDigest="$(set -x
        RunTimed "${resolveTimeout}" skopeo inspect --no-tags --format '{{.Digest}}' "docker://${recoveryRef}")" ||
        Die "cannot resolve ${recoveryRef} to a digest (status $?; 124: BSOD_DET__RECOVERY__RESOLVE_TIMEOUT expired); ${pinHint}"
    [[ "${recoveryDigest}" =~ ^sha256:[0-9a-f]{64}$ ]] ||
        Die "resolving ${recoveryRef} returned no valid digest (got: '${recoveryDigest}'); ${pinHint}"
    recoveryImage="${recoveryRef}@${recoveryDigest}"
fi
((isIntentional)) || set -x
((isIntentional)) || recoveryTraced="${recoveryImage%%@sha256:*}@sha256:<not traced>"

typeset runId=''; runId="$(date -u +%Y%m%dT%H%M%SZ)-${mode}-$$-${RANDOM}"
typeset outDir="${evidenceRoot}/${runId}"
typeset metadataFile="${outDir}/recovery-metadata.json" readyFile="${outDir}/watcher-ready"
((isIntentional)) || set +x
typeset -a commonArgArr=(
    --ns "${ns}" --vm "${vm}" --out "${outDir}" --metadata "${metadataFile}" --run-id "${runId}"
    --evidence-mount "${evidenceRoot}" --evidence-volume-kind "${evidenceKind}" --evidence-storage-id "${evidenceId}"
    --snap-class "${snapClass}" --recovery-image "${recoveryImage}" --memory-dump-pvc "${memoryPvc}"
)
typeset -a preflightArgArr=("${commonArgArr[@]}") watchArgArr=("${commonArgArr[@]}" --ready-file "${readyFile}")
((isIntentional)) || set -x
if ((isIntentional)); then
    # `--require-trigger` makes preflight also require NotMyFault on the guest.
    preflightArgArr+=(--require-trigger)
    watchArgArr+=(--intentional)
fi
# The missing watch-mode default is created only now, after every check above: one level, mode 0700 (umask 077), and
# never through an existing path, so a symlink or file placed there in the meantime stops the run.
if ((isEvidenceMissing)); then
    mkdir -- "${evidenceRoot}" || Die "cannot create the default evidence directory ${evidenceRoot}"
fi
mkdir "${outDir}" || Die "cannot create unique run directory ${outDir}"

# `timeout` runs preflight in its own process group, so a foreground run would hold INT/TERM until preflight ends.
# In the background, a trapped signal interrupts `wait` at once and Cleanup stops preflight through `timeout`.
((isIntentional)) || {
    : "${timeoutArr[@]}" "${preflightTimeout}" "${hostDir}/preflight-rhov.sh" \
        "${preflightArgArr[@]/#*@sha256:*/"${recoveryTraced}"}"
    set +x
}
"${timeoutArr[@]}" "${preflightTimeout}" "${hostDir}/preflight-rhov.sh" "${preflightArgArr[@]}" &
((isIntentional)) || set -x
preflightPid=$!
wait "${preflightPid}" || es=$?
preflightPid=''
((es == 0)) || Die "preflight failed with status ${es} (124: BSOD_DET__PREFLIGHT__TIMEOUT expired); see its error above" "${es}"
# One jq call reads both launcher values; an empty or missing value stops the run before any domain or guest call.
typeset launcherTsv='' pod='' dom=''
launcherTsv="$(jq -er '[.launcherPod, .domain] | select(all(type == "string" and . != "")) | @tsv' "${metadataFile}")" ||
    Die "preflight metadata does not name the launcher Pod and domain: ${metadataFile}"
IFS=$'\t' read -r pod dom 0<<< "${launcherTsv}"
# Read by guest-agent.py for the dump cleanup and the intentional crash command. The watcher inherits them; its bridge
# accepts the domain only as <ns>_<vm>, which is what preflight records.
export BSOD_DET__POD__NAME="${pod}" BSOD_DET__DOMAIN__NAME="${dom}"

# Best effort: hot-add pvpanic so the BSOD is reported to QEMU instead of a hard reset, and persist
# on_crash=preserve (effective only if KubeVirt keeps that definition).
# shellcheck disable=SC2016 # Expanded by the launcher Pod shell.
Oc 25 exec "${pod}" -- bash -o pipefail -xc '
    es=0
    virsh qemu-monitor-command "${1}" --hmp "device_add pvpanic-pci,id=pvpanic0" || es=1
    { virsh dumpxml "${1}" | sed "s|<on_crash>.*</on_crash>|<on_crash>preserve</on_crash>|" 1> /tmp/dom-patch.xml &&
        virsh define /tmp/dom-patch.xml 1> /dev/null; } || es=1
    rm -f /tmp/dom-patch.xml
    exit "${es}"
' '' "${dom}" || : 'WARN: domain crash-behaviour patch failed (non-fatal, evidence capture may be limited)'

# Pre-crash copies for the evidence package; the VMI spec stays readable even if the launcher Pod fails after the BSOD.
Oc 25 exec "${pod}" -- virsh dumpxml "${dom}" 1> "${outDir}/pre-bsod-domain.xml" || rm -f "${outDir}/pre-bsod-domain.xml"
Oc 10 get "vmi/${vm}" -o json 1> "${outDir}/vmi-spec.json" || rm -f "${outDir}/vmi-spec.json"

if ((isIntentional)); then
    # Clear old dumps so any dump found after the crash belongs to this run, then prove the guest is clean.
    typeset cleanState=''
    cleanState="$(RunTimed 60 "${guestAgentArr[@]}" exec powershell.exe -NoProfile -Command \
        "Remove-Item 'C:\Windows\MEMORY.DMP' -Force -ErrorAction SilentlyContinue; Remove-Item 'C:\Windows\Minidump\*.dmp' -Force -ErrorAction SilentlyContinue; [ordered]@{memory=(Test-Path 'C:\Windows\MEMORY.DMP');minidumpCount=@(Get-ChildItem 'C:\Windows\Minidump\*.dmp' -ErrorAction SilentlyContinue).Count}|ConvertTo-Json -Compress")" ||
        Die 'guest dump cleanup command failed or timed out' "$?"
    jq -e '.memory == false and .minidumpCount == 0' 0<<< "${cleanState}" 1> /dev/null ||
        Die "guest dump cleanup could not be proven: ${cleanState}"
fi

# The watcher reads BSOD_DET__TIMEOUT__ARMED before the legacy BSOD_DET__ARMED__TIMEOUT, so the validated deadline goes
# under that name.
((isIntentional)) || {
    : BSOD_DET__TIMEOUT__ARMED="${armedTimeout}" bash "${hostDir}/bsod-watcher.sh" \
        "${watchArgArr[@]/#*@sha256:*/"${recoveryTraced}"}"
    set +x
}
BSOD_DET__TIMEOUT__ARMED="${armedTimeout}" bash "${hostDir}/bsod-watcher.sh" "${watchArgArr[@]}" &
((isIntentional)) || set -x
watcherPid=$!

# Poll with `read` (no subshell per check) until the watcher publishes this run's ID.
typeset readyId=''
typeset -i readyDeadline=$((SECONDS + readyTimeout))
until [ -s "${readyFile}" ] && read -r readyId 0< "${readyFile}" && [ "${readyId}" = "${runId}" ]; do
    if ! kill -0 "${watcherPid}"; then
        wait "${watcherPid}" || es=$?
        watcherPid=''
        Die "watcher exited (status ${es}) before publishing readiness; inspect ${outDir}" "$((es ? es : 1))"
    fi
    ((SECONDS < readyDeadline)) || Die "watcher readiness timed out after ${readyTimeout}s"
    sleep 1
done

printf '%s: watcher armed for %s/%s (run %s).\n' "${scrName}" "${ns}" "${vm}" "${runId}"
if ((isIntentional)); then
    # Returns once the guest agent confirms the process started or the guest disconnects.
    RunTimed 90 "${guestAgentArr[@]}" exec-crash "${nmfGuest}" /accepteula /crash "${crashType}" 1> /dev/null ||
        Die 'intentional guest crash command exited nonzero or did not disconnect as expected' "$?"
else
    printf '%s: watching passively; nothing is injected. Evidence is captured if the guest crashes within %ss (BSOD_DET__ARMED__TIMEOUT).\n' \
        "${scrName}" "${armedTimeout}"
fi

wait "${watcherPid}" || es=$?
watcherPid=''
((es == 0)) || Die "watcher/recovery pipeline failed with status ${es}; inspect ${outDir}" "${es}"
jq -e --arg run "${runId}" '.ok == true and .runId == $run' "${outDir}/evidence-summary.json" 1> /dev/null ||
    Die 'current-run evidence summary is absent or reports failure'

# The watcher stopped the VM before the offline extraction and never restarts it, so it must still be Stopped.
typeset vmStatus=''
vmStatus="$(Oc 30 get "vm/${vm}" -o jsonpath='{.status.printableStatus}')" ||
    Die "cannot read the status of VM ${ns}/${vm} after extraction"
[ "${vmStatus}" = Stopped ] || Die "VM ${ns}/${vm} is '${vmStatus}' after extraction, expected Stopped"
printf '%s: evidence verified in %s; VM %s/%s left Stopped.\n' "${scrName}" "${outDir}" "${ns}" "${vm}"

true
