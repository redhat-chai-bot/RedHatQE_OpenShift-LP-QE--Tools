#!/usr/bin/env bash
# Fail-closed RHOV preflight validation before crash injection and watcher arming.
# Verifies: local inputs and helpers, evidence storage, cluster permissions, VM/VMI state, storage
# configuration, recovery-image capability and the guest's crash settings.
# Produces the metadata JSON consumed by bsod-watcher.sh and extract--guest-os--crash-info.sh.
# Side effects, only after the args, tools, config and local-inputs phases pass: the run output
# directory is created when missing (only after its placement is validated) and set to mode 0700, and
# a durability probe file is written and removed in it; missing evidence and memory-dump PVCs are
# created; a temporary probe Pod runs and is deleted on exit. In the guest it uploads and runs the
# read-only validate-crash-settings.ps1 with crash-control.json (C:\Windows\Temp); with
# --require-trigger it also checks that the operator-provisioned C:\Temp\nmf\notmyfaultc64.exe exists
# (preflight never downloads, stages or runs it). No VM lifecycle, registry, page file, agent
# installation or reboot changes (runStrategy must be Manual).
# Phases run in this order and Die names the failing one: args, tools, config, local-inputs,
# evidence-storage, run-output, vm, storage, rbac, recovery-image, guest, metadata.
set -euxo pipefail; shopt -s inherit_errexit
umask 077

typeset srcDir=''; srcDir="$(dirname -- "${BASH_SOURCE[0]}")"
typeset scrName="${BASH_SOURCE[0]##*/}"
typeset appDir="${srcDir}/../../.."
# All configuration: environment defaults overridden by the flags in flagArr; paths are canonicalized in place once validated.
# BSOD_DET__VALIDATE__CRASH_SETTINGS overrides the read-only guest validator path.
# BSOD_DET__CONFIGURE__DUMPS is a deprecated alias kept for existing callers; it must name a copy of
# validate-crash-settings.ps1 (any other file name is refused before anything runs, and the output
# must come from that validator). There is no fallback to the former configuration script.
typeset -A cfgArr=(
    [ns]='' [vm]='' [outDir]='' [metadataFile]='' [runId]='' [diskTarget]='' [isTriggerRequired]=0
    [snapClass]="${BSOD_DET__SNAPSHOT__CLASS:-}" [recoveryImage]="${BSOD_DET__RECOVERY__IMAGE:-}"
    [memoryPvc]="${BSOD_DET__MEMORY__DUMP_PVC:-}" [evidenceRoot]="${BSOD_DET__EVIDENCE__MOUNT:-}"
    [evidenceKind]="${BSOD_EVIDENCE_VOLUME_KIND:-}" [evidenceId]="${BSOD_DET__EVIDENCE__STORAGE_ID:-}"
    [evidenceSize]="${BSOD_DET__EVIDENCE__STORAGE_SIZE:-200Gi}" [minFreeGiB]="${BSOD_DET__EVIDENCE__MIN_FREE_GIB:-20}"
    [guestAgentBin]="${BSOD_DET__GUEST_AGENT__BIN:-}"
    # Empty unless overridden: FindFile resolves the default in the local-inputs phase.
    [validatorScript]="${BSOD_DET__VALIDATE__CRASH_SETTINGS:-${BSOD_DET__CONFIGURE__DUMPS:-}}"
    [crashControlFile]="${BSOD_DET__CRASH_CONTROL__FILE:-}"
    [guestCtlFile]='C:\Windows\Temp\crash-control.json'
)
typeset -A flagArr=(
    [--ns]=ns [--vm]=vm [--out]=outDir [--metadata]=metadataFile [--run-id]=runId
    [--evidence-mount]=evidenceRoot [--evidence-volume-kind]=evidenceKind [--evidence-storage-id]=evidenceId
    [--snap-class]=snapClass [--recovery-image]=recoveryImage [--memory-dump-pvc]=memoryPvc [--disk-target]=diskTarget
)
# Validated facts for the metadata document, keyed by metadata field name; every value is a string.
typeset -A metaArr=()
typeset phase=args probePod='' temporaryDir='' evidenceMount='' mountJson='' mountFs='' key='' item='' verb='' resource=''
typeset -i isProbeCreated=0 isTestMode=0 isEvidencePvcRequired=0 isPingOk=0 i=0 waitSec=120 pingTries=5

function Die () {
    : "preflight-rhov: ERROR: [${phase}] $*"
    false
}
# Prints the path of the one file named $1 in the source directories below, so preflight does not
# hardcode which directory a file lives in (files have moved between them before). A directory that
# does not exist is skipped; no match, or a match in more than one directory, is fatal.
function FindFile () {
    typeset name="${1:?}"; (($#)) && shift
    typeset dir=''
    typeset -a hitArr=()
    for dir in scripts/guest scripts/host scripts/bsod-pipeline data; do
        [[ ! -f "${appDir}/src/${dir}/${name}" ]] || hitArr+=("${appDir}/src/${dir}/${name}")
    done
    case "${#hitArr[@]}" in
      (1) printf '%s\n' "${hitArr[0]}";;
      (0) Die "required file not found under guest/host/bsod-pipeline/data: ${name}";;
      (*) Die "ambiguous file name present in more than one directory: ${name} (${hitArr[*]})";;
    esac
    true
}
function ValidName () {
    typeset value="${1:?}"; (($#)) && shift
    typeset label="${1:?}"; (($#)) && shift
    [[ "${value}" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || Die "${label} '${value}' is not a valid Kubernetes DNS label"
    true
}
# RunTimed — tools without built-in timeout flags (python3, virtctl, findmnt).
# For oc API calls, use oc --request-timeout directly.
function RunTimed () {
    typeset seconds="${1:?}"; (($#)) && shift
    timeout --signal=TERM --kill-after=5 "${seconds}" "$@"
}
function Cleanup () {
    ((isProbeCreated == 0)) || oc --request-timeout=20s delete pod "${probePod}" -n "${cfgArr[ns]}" --ignore-not-found --wait=true --timeout=15s 1> /dev/null || true
    isProbeCreated=0
    [ -z "${temporaryDir}" ] || rm -rf "${temporaryDir}"
    true
}
# Polls .status.phase of a resource in namespace cfgArr[ns] for up to waitSec seconds; the named state variable moves
# Waiting -> Done (wanted phase reached) | Failed (failure phase reached) | TimedOut (deadline passed).
# Polling stays in the calling shell (no command substitution), so the INT/TERM traps also end it.
function AwaitPhase () {
    typeset -n stateRef="${1:?}"; (($#)) && shift
    typeset kind="${1:?}"; (($#)) && shift
    typeset name="${1:?}"; (($#)) && shift
    typeset donePhase="${1:?}"; (($#)) && shift
    typeset failPhase="${1?}"; (($#)) && shift
    typeset -i interval="${1:?}"; (($#)) && shift
    typeset current='' deadline=$((SECONDS + waitSec))
    stateRef=Waiting
    while [[ "${stateRef}" == Waiting ]]; do
        if ((SECONDS >= deadline)); then stateRef=TimedOut; break; fi
        current="$(oc --request-timeout=30s get "${kind}" "${name}" -n "${cfgArr[ns]}" -o jsonpath='{.status.phase}' || true)"
        if [[ "${current}" == "${donePhase}" ]]; then stateRef=Done
        elif [[ -n "${failPhase}" && "${current}" == "${failPhase}" ]]; then stateRef=Failed
        else : "waiting for ${kind} ${name} (current phase: ${current})"; sleep "${interval}"
        fi
    done
    true
}
# In namespace cfgArr[ns], only a PVC reported NotFound is created (Filesystem, ReadWriteOnce, given storage class and size)
# and must bind within waitSec seconds; other read errors fail. The PVC must then be Bound and in Filesystem volume mode.
function EnsurePVC () {
    typeset label="${1:?}"; (($#)) && shift
    typeset pvc="${1:?}"; (($#)) && shift
    typeset storageClass="${1:?}"; (($#)) && shift
    typeset size="${1:?}"; (($#)) && shift
    typeset pvcJson='' bindState=''
    pvcJson="$(oc --request-timeout=30s get pvc "${pvc}" -n "${cfgArr[ns]}" -o json --ignore-not-found)" || Die "cannot read ${label} PVC ${cfgArr[ns]}/${pvc}"
    [[ -n "${pvcJson}" ]] || {
        jq -n --arg name "${pvc}" --arg ns "${cfgArr[ns]}" --arg sc "${storageClass}" --arg size "${size}" \
          '{apiVersion:"v1",kind:"PersistentVolumeClaim",metadata:{name:$name,namespace:$ns},spec:{accessModes:["ReadWriteOnce"],storageClassName:$sc,resources:{requests:{storage:$size}},volumeMode:"Filesystem"}}' |
          oc --request-timeout=30s apply -f - 1> /dev/null || Die "failed to create ${label} PVC ${pvc}"
        AwaitPhase bindState pvc "${pvc}" Bound '' 5
        [[ "${bindState}" == Done ]] || Die "${label} PVC ${pvc} failed to bind within ${waitSec} seconds"
        pvcJson="$(oc --request-timeout=30s get pvc "${pvc}" -n "${cfgArr[ns]}" -o json)" || Die "cannot read ${label} PVC ${cfgArr[ns]}/${pvc}"
    }
    jq -e '.status.phase == "Bound" and (.spec.volumeMode // "Filesystem") == "Filesystem"' <<<"${pvcJson}" 1> /dev/null || Die "${label} PVC must be Bound and Filesystem mode"
    true
}
trap Cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

while (($#)); do
    case "${1}" in
      (--require-trigger) cfgArr[isTriggerRequired]=1; shift;;
      (-h|--help)
        echo "usage: ${scrName} --ns NS --vm VM --out RUN_DIR --metadata FILE --run-id ID --evidence-mount MOUNT --evidence-volume-kind pvc|network|csi --evidence-storage-id ID --snap-class CLASS --recovery-image IMAGE@sha256:DIGEST --memory-dump-pvc PVC [--disk-target vda] [--require-trigger]"
        exit 0
        ;;
      (*)
        [[ -n "${1}" && -n "${flagArr[${1}]:-}" ]] || Die "unknown argument: ${1}"  # -n first: an empty subscript is an error
        cfgArr[${flagArr[${1}]}]="${2:?}"; shift 2
        ;;
    esac
done

phase=tools
for item in oc virtctl jq python3 sha256sum findmnt timeout realpath sync; do command -v "${item}" 1> /dev/null || Die "required local tool '${item}' is not installed"; done

phase=config
for key in ns vm outDir metadataFile runId; do
    [[ -n "${cfgArr[${key}]}" ]] || Die '--ns, --vm, --out, --metadata, and --run-id are required'
done
# Checked in order: <cfgArr key> <ERE the value must match; '.' means non-empty> <failure message>.
# An empty validatorScript is resolved by name in the local-inputs phase.
typeset -a cfgRuleArr=(
    runId           '^[a-zA-Z0-9][a-zA-Z0-9._-]{5,80}$'      "run ID '${cfgArr[runId]}' is invalid"
    snapClass       .                                        'snapshot class is required'
    recoveryImage   '@sha256:[0-9a-fA-F]{64}$'               "--recovery-image or BSOD_DET__RECOVERY__IMAGE must be digest-pinned as IMAGE[:TAG]@sha256:<64 hex digits>, got: ${cfgArr[recoveryImage]:-<empty>}"
    memoryPvc       .                                        'a dedicated KubeVirt memory-dump PVC is required'
    evidenceKind    '^(pvc|network|csi)$'                    'evidence volume kind must explicitly be pvc, network, or csi'
    evidenceId      '^[A-Za-z0-9][A-Za-z0-9._:/-]+$'         'evidence storage ID is required and must be stable'
    minFreeGiB      '^(0|[1-9][0-9]{0,5})$'                  "BSOD_DET__EVIDENCE__MIN_FREE_GIB '${cfgArr[minFreeGiB]}' must be a whole number of GiB (0-999999)"
    validatorScript '^$|(^|/)validate-crash-settings\.ps1$'  "refusing to run ${cfgArr[validatorScript]}: the guest validator must be validate-crash-settings.ps1"
)
for ((i = 0; i < ${#cfgRuleArr[@]}; i += 3)); do
    [[ "${cfgArr[${cfgRuleArr[i]}]}" =~ ${cfgRuleArr[i + 1]} ]] || Die "${cfgRuleArr[i + 2]}"
done
for item in ns:namespace vm:VM snapClass:snapshot-class memoryPvc:memory-dump-PVC; do ValidName "${cfgArr[${item%%:*}]}" "${item#*:}"; done
[[ -n "${BSOD_DET__CONFIGURE__DUMPS:-}" && -z "${BSOD_DET__VALIDATE__CRASH_SETTINGS:-}" ]] && : 'preflight-rhov: WARN: BSOD_DET__CONFIGURE__DUMPS is deprecated; set BSOD_DET__VALIDATE__CRASH_SETTINGS instead'

phase=local-inputs
[[ -d "${srcDir}" && -r "${srcDir}" && -x "${srcDir}" ]] || Die "host scripts directory not accessible: ${srcDir}"
# A passive run (no --require-trigger) without BSOD_DET__GUEST_AGENT__BIN makes every guest call through
# bridge--host-guest.py and does not need guest-agent.py; any other run uses guest-agent.py (or the override) as before.
typeset -i isBridgeOnly=0
((cfgArr[isTriggerRequired] != 0)) || [[ -n "${cfgArr[guestAgentBin]}" ]] || isBridgeOnly=1
typeset -a readHelperArr=(guest-agent.py reliability.py)
((isBridgeOnly == 0)) || readHelperArr=(reliability.py)
# bsod-watcher.sh runs the extractor and collect-host-signals.sh from this directory after a crash, and
# reliability.py through python3; preflight runs guest-agent.py (as bsod-runner.sh does) or, in a passive run,
# bridge--host-guest.py (found by name below), and reliability.py itself. Checking them here stops a run before
# arming instead of losing the evidence of a crash it cannot process.
for item in extract--guest-os--crash-info.sh collect-host-signals.sh; do
    [[ -f "${srcDir}/${item}" && -x "${srcDir}/${item}" ]] || Die "watcher helper is missing or not executable: ${srcDir}/${item}"
done
for item in "${readHelperArr[@]}"; do
    [[ -f "${srcDir}/${item}" && -r "${srcDir}/${item}" ]] || Die "watcher helper is missing or not readable: ${srcDir}/${item}"
done
# Files preflight reads or runs itself are found by name. Each is a separate assignment, so a FindFile
# failure stops the script here (a failure inside a declaration or a command argument would not).
[[ -n "${cfgArr[validatorScript]}" ]] || cfgArr[validatorScript]="$(FindFile validate-crash-settings.ps1)"
[[ -n "${cfgArr[crashControlFile]}" ]] || cfgArr[crashControlFile]="$(FindFile crash-control.json)"
[[ -r "${cfgArr[validatorScript]}" && -r "${cfgArr[crashControlFile]}" ]] || Die 'guest validation inputs are missing'
typeset guestAgentPy=''; ((isBridgeOnly)) || guestAgentPy="$(FindFile guest-agent.py)"
typeset reliabilityPy=''; reliabilityPy="$(FindFile reliability.py)"
typeset -a guestAgentArr=(python3 "${guestAgentPy}")
[[ -z "${cfgArr[guestAgentBin]}" ]] || guestAgentArr=("${cfgArr[guestAgentBin]}")
# A passive run without BSOD_DET__GUEST_AGENT__BIN sends its fixed read-only guest calls (agent ping, crash-settings
# validation, guest paths, pre-crash dump inventory) through bridge--host-guest.py, which targets only the exported Pod
# and <ns>_<vm> domain. Its psfile adds no execution-policy override, so a guest policy that blocks the validator stops
# the run; there is no retry through guest-agent.py. A --require-trigger run, or one with BSOD_DET__GUEST_AGENT__BIN,
# keeps one helper for every guest call, as before.
typeset -a checkAgentArr=("${guestAgentArr[@]}")
typeset policyHint=''
if ((isBridgeOnly)); then
    typeset bridgePy=''; bridgePy="$(FindFile bridge--host-guest.py)"
    [[ -r "${bridgePy}" ]] || Die "guest bridge is not readable: ${bridgePy}"
    # The bridge also reads BSOD_DET__NS; dropping an inherited value keeps it on the namespace preflight exports.
    checkAgentArr=(env -u BSOD_DET__NS python3 "${bridgePy}")
    policyHint=' (passive run: the guest execution policy applies, nothing is bypassed; a refusal shows above)'
fi
for item in get download; do
    RunTimed 10 virtctl memory-dump "${item}" --help 1> /dev/null || Die "virtctl does not provide memory-dump ${item}"
done

phase=evidence-storage
# evidenceRoot no longer has to be a dedicated, pre-mounted filesystem (no privileged one-time
# `mount` required): a plain directory is enough, as long as it has enough free space. Preflight only
# checks it and never creates it: the callers (bsod-runner.sh, bsod-watcher.sh) create the
# run directory inside it before invoking preflight. `findmnt -T` (the mount that contains any path)
# replaces `-M` (exact mount point only), so the filesystem type and free space of whatever backs the
# path are still known without requiring evidenceRoot itself to be that mount's exact target.
[[ -d "${cfgArr[evidenceRoot]}" && ! -L "${cfgArr[evidenceRoot]}" ]] || Die "evidence directory must already exist and not be a symlink: ${cfgArr[evidenceRoot]}"
cfgArr[evidenceRoot]="$(realpath -e "${cfgArr[evidenceRoot]}")"
typeset identityMarker="${cfgArr[evidenceRoot]}/.bsod-storage-identity"
if [[ -f "${identityMarker}" && ! -L "${identityMarker}" && "$(<"${identityMarker}")" == "${cfgArr[evidenceId]}" ]]; then
    : 'preflight-rhov: evidence storage validated (identity marker present, test mode)'
    isTestMode=1
fi
# The filesystem record is kept as jq-validated JSON; it becomes the metadata evidenceMount object
# (schema unchanged: target/source/fsType/device).
if ((isTestMode)); then
    evidenceMount="$(jq -cn --arg target "${cfgArr[evidenceRoot]}" '{target:$target,source:"test-volume",fsType:"ext4",device:"test-device"}')"
else
    mountJson="$(RunTimed 10 findmnt -J -b -T "${cfgArr[evidenceRoot]}" -o TARGET,SOURCE,FSTYPE,MAJ:MIN,AVAIL)" || Die "${cfgArr[evidenceRoot]} is not on a known filesystem"
    evidenceMount="$(jq -ce '.filesystems[0] | {target,source,fsType:.fstype,device:.["maj:min"]} | select(all(.[]; type == "string"))' <<<"${mountJson}")" || Die 'findmnt returned an incomplete filesystem record'
    mountFs="$(jq -r .fsType <<<"${evidenceMount}")"
    case "${mountFs}" in (overlay|tmpfs|ramfs|rootfs) Die "ephemeral evidence filesystem is forbidden: ${mountFs}";; esac
    [[ "${cfgArr[evidenceKind]}" != network || "${mountFs}" =~ ^(nfs|nfs4|cifs|ceph|glusterfs|fuse\..+)$ ]] || Die "network evidence kind requires a network filesystem, got ${mountFs}"
    # Memory dumps alone can exceed 16GiB; guard against a plain (non-dedicated) directory running
    # out of room mid-run. Override with BSOD_DET__EVIDENCE__MIN_FREE_GIB (validated in config) if the default is wrong.
    typeset availBytes=''; availBytes="$(jq -r '.filesystems[0].avail // empty' <<<"${mountJson}")"
    typeset -i minFreeBytes=$((cfgArr[minFreeGiB] * 1024 * 1024 * 1024))
    [[ "${availBytes}" =~ ^[0-9]+$ ]] || Die "findmnt did not report free space for ${cfgArr[evidenceRoot]}"
    ((availBytes >= minFreeBytes)) || Die "insufficient free space at evidence root ${cfgArr[evidenceRoot]}: ${availBytes} bytes available, need >= ${minFreeBytes} bytes (override with BSOD_DET__EVIDENCE__MIN_FREE_GIB)"
fi
# Fast-fail on bad evidence PVC name before contacting cluster further. Its existence check and
# auto-creation happen later, once storageClass is known from the guest disk.
[[ "${isTestMode}" -eq 0 || "${cfgArr[evidenceKind]}" != network ]] && isEvidencePvcRequired=1
((isEvidencePvcRequired == 0)) || ValidName "${cfgArr[evidenceId]}" evidence-PVC

phase=run-output
# Placement is validated on the resolved path before anything is created, so a rejected --out leaves
# nothing behind. Only the last component can be missing: its parent must be the evidence root.
cfgArr[outDir]="$(realpath -m "${cfgArr[outDir]}")"; cfgArr[metadataFile]="$(realpath -m "${cfgArr[metadataFile]}")"
[[ "${cfgArr[outDir]}" == "${cfgArr[evidenceRoot]}/"* && "$(dirname "${cfgArr[outDir]}")" == "${cfgArr[evidenceRoot]}" ]] || Die 'run output must be one unique direct child of the validated evidence mount'
[[ "$(basename "${cfgArr[outDir]}")" == "${cfgArr[runId]}" ]] || Die 'run output basename must equal the run ID'
mkdir -p "${cfgArr[outDir]}"; chmod 0700 "${cfgArr[outDir]}"
[[ -z "$(find "${cfgArr[outDir]}" -mindepth 1 -maxdepth 1 -print -quit)" ]] || Die "run output is not empty: ${cfgArr[outDir]}"
typeset probe=''; probe="$(mktemp "${cfgArr[outDir]}/.write-probe.XXXXXX")"; printf 'durability-probe\n' > "${probe}"; sync "${probe}"; rm -f "${probe}"

phase=vm
temporaryDir="$(mktemp -d "${TMPDIR:-/tmp}/bsod-preflight.XXXXXX")"
typeset vmFile="${temporaryDir}/vm.json" vmiFile="${temporaryDir}/vmi.json" xmlFile="${temporaryDir}/domain.xml"
# runStrategy must be Manual — preflight must not patch it.
oc --request-timeout=30s get vm "${cfgArr[vm]}" -n "${cfgArr[ns]}" -o json > "${vmFile}" || Die "cannot read VirtualMachine ${cfgArr[ns]}/${cfgArr[vm]}"
jq -e '.spec.runStrategy == "Manual"' "${vmFile}" 1> /dev/null || Die 'VM runStrategy must be Manual; preflight will not patch it'
oc --request-timeout=30s get vmi "${cfgArr[vm]}" -n "${cfgArr[ns]}" -o json > "${vmiFile}" || Die "running VMI ${cfgArr[ns]}/${cfgArr[vm]} is required"
jq -e '.status.phase == "Running"' "${vmiFile}" 1> /dev/null || Die 'VMI phase must be Running'
metaArr[node]="$(jq -r '.status.nodeName // ""' "${vmiFile}")"
metaArr[launcherPod]="$(oc --request-timeout=30s get pod -n "${cfgArr[ns]}" -l "kubevirt.io/vm=${cfgArr[vm]}" -o json |
  jq -er '[.items[] | select(.status.phase == "Running") | .metadata.name] | select(length == 1) | .[0]')" || Die 'exactly one running virt-launcher pod is required'
metaArr[domain]="${cfgArr[ns]}_${cfgArr[vm]}"
oc --request-timeout=30s exec -n "${cfgArr[ns]}" "${metaArr[launcherPod]}" -- virsh dumpxml "${metaArr[domain]}" > "${xmlFile}" || Die 'cannot read libvirt domain XML for disk/PVC correlation'
typeset -a mapArgArr=(--vmi-json "${vmiFile}" --domain-xml "${xmlFile}"); [[ -z "${cfgArr[diskTarget]}" ]] || mapArgArr+=(--target "${cfgArr[diskTarget]}")
typeset mapping=''; mapping="$(RunTimed 15 python3 "${reliabilityPy}" map-disk "${mapArgArr[@]}")" || Die 'selected libvirt target does not map uniquely to a VMI PVC/DataVolume'
for key in guestPvc diskTarget diskName; do
    metaArr[${key}]="$(jq -er --arg key "${key}" '.[$key] | strings' <<<"${mapping}")" || Die "disk mapping has no ${key}"
done
ValidName "${metaArr[guestPvc]}" guest-PVC
typeset pvcJson=''; pvcJson="$(oc --request-timeout=30s get pvc "${metaArr[guestPvc]}" -n "${cfgArr[ns]}" -o json)" || Die "cannot read guest PVC ${metaArr[guestPvc]}"
jq -e '.spec | .volumeMode == "Block" and ([.storageClassName, .resources.requests.storage] | all(type == "string" and length > 0))' <<<"${pvcJson}" 1> /dev/null || Die 'snapshot recovery requires a Block-mode guest PVC with storage class and requested size'
metaArr[storageClass]="$(jq -r .spec.storageClassName <<<"${pvcJson}")"
metaArr[storageSize]="$(jq -r .spec.resources.requests.storage <<<"${pvcJson}")"
metaArr[volumeMode]="$(jq -r .spec.volumeMode <<<"${pvcJson}")"

phase=storage
# Evidence PVC sized to hold multiple run evidence dirs; memory-dump PVC sized like the guest disk.
((isEvidencePvcRequired == 0)) || EnsurePVC evidence "${cfgArr[evidenceId]}" "${metaArr[storageClass]}" "${cfgArr[evidenceSize]}"
# Checked before EnsurePVC so the guest system disk can never become the target of a PVC apply.
[[ "${cfgArr[memoryPvc]}" != "${metaArr[guestPvc]}" ]] || Die 'memory-dump PVC must be distinct from the guest system disk'
EnsurePVC memory-dump "${cfgArr[memoryPvc]}" "${metaArr[storageClass]}" "${metaArr[storageSize]}"
# Snapshot class driver must match PVC provisioner — mismatches produce silent failures at snapshot time.
metaArr[storageProvisioner]="$(oc --request-timeout=30s get storageclass "${metaArr[storageClass]}" -o json | jq -er .provisioner)" || Die "cannot read the provisioner of storage class ${metaArr[storageClass]}"
typeset snapshotDriver=''; snapshotDriver="$(oc --request-timeout=30s get volumesnapshotclass "${cfgArr[snapClass]}" -o json | jq -er .driver)" || Die "cannot read the driver of snapshot class ${cfgArr[snapClass]}"
[[ "${snapshotDriver}" == "${metaArr[storageProvisioner]}" ]] || Die 'snapshot class driver does not match guest PVC provisioner'
oc --request-timeout=30s api-resources --api-group snapshot.storage.k8s.io -o name | grep -x volumesnapshots.snapshot.storage.k8s.io 1> /dev/null || Die 'VolumeSnapshot API v1 is unavailable'

phase=rbac
# bsod-watcher.sh downloads the memory dump with `virtctl vmexport download --port-forward -n <namespace>`, which
# opens a port-forward through the portforward subresource of the export server Pod in that namespace. `auth can-i`
# reads a slash as TYPE/NAME (pods/portforward would mean a Pod named portforward), so the subresource is passed with
# --subresource.
[[ "$(oc --request-timeout=30s auth can-i create pods --subresource=portforward -n "${cfgArr[ns]}")" == yes ]] ||
    Die "RBAC denies 'create' on the pods/portforward subresource in namespace ${cfgArr[ns]} (needed by virtctl vmexport download --port-forward)"
typeset -a permArr=(
  'get virtualmachines.kubevirt.io' 'update virtualmachines.kubevirt.io'
  'get virtualmachineinstances.kubevirt.io' 'update virtualmachines/stop.subresources.kubevirt.io'
  'update virtualmachines/start.subresources.kubevirt.io' 'get pods' 'create pods' 'delete pods'
  'create pods/exec' 'get pods/log' 'get events' 'watch events' 'get persistentvolumeclaims'
  'create persistentvolumeclaims' 'delete persistentvolumeclaims'
  'create volumesnapshots.snapshot.storage.k8s.io' 'get volumesnapshots.snapshot.storage.k8s.io'
  'delete volumesnapshots.snapshot.storage.k8s.io'
)
for item in "${permArr[@]}"; do
    read -r verb resource <<<"${item}"
    [[ "$(oc --request-timeout=30s auth can-i "${verb}" "${resource}" -n "${cfgArr[ns]}")" == yes ]] || Die "RBAC denies '${verb} ${resource}'"
done

phase=recovery-image
# Probe pod verifies the recovery image has bash + guestfish before watcher is armed. It is marked for
# cleanup before the apply, so a pod created by an apply that still reports failure is deleted too.
probePod="bsod-probe-$(printf '%s' "${cfgArr[runId],,}" | tr -cd 'a-z0-9-' | cut -c1-35)-$$"
isProbeCreated=1
jq -n --arg name "${probePod}" --arg ns "${cfgArr[ns]}" --arg image "${cfgArr[recoveryImage]}" \
  '{apiVersion:"v1",kind:"Pod",metadata:{name:$name,namespace:$ns},spec:{restartPolicy:"Never",automountServiceAccountToken:false,containers:[{name:"probe",image:$image,command:["/bin/bash","-ceu","command -v guestfish; command -v bash; guestfish --version"],securityContext:{allowPrivilegeEscalation:false,readOnlyRootFilesystem:true,runAsNonRoot:true,seccompProfile:{type:"RuntimeDefault"},capabilities:{drop:["ALL"]}}}]}}' |
  oc --request-timeout=30s apply -f - 1> /dev/null || Die 'cannot create recovery-image capability probe'
typeset probeState=''; AwaitPhase probeState pod "${probePod}" Succeeded Failed 2
case "${probeState}" in
  (Done) ;;
  (Failed) Die 'recovery-image capability probe failed (bash/guestfish contract)';;
  (*) Die 'recovery-image capability probe timed out';;
esac
Cleanup

phase=guest
# guest-agent.py and bridge--host-guest.py identify their target from these variables (BSOD_DET__NAMESPACE is required
# when the VM name is set); bsod-runner.sh exports the launcher Pod and domain the same way for its guest commands.
export BSOD_DET__NAMESPACE="${cfgArr[ns]}" BSOD_DET__VM__NAME="${cfgArr[vm]}" BSOD_DET__POD__NAME="${metaArr[launcherPod]}" BSOD_DET__DOMAIN__NAME="${metaArr[domain]}"
# The QEMU guest agent is installed and checked when the golden image is built (configure--OS.ps1
# -task 0x02 installs it and verifies the QEMU-GA service). There is no bootstrap: installing the
# agent needs a responding agent, so an unresponsive agent is a golden-image problem.
for ((i = 1; i <= pingTries; i++)); do
    RunTimed 15 "${checkAgentArr[@]}" ping 1> /dev/null && { isPingOk=1; break; }
    : "qemu guest agent ping attempt ${i} failed; retrying..."
    sleep 3
done
((isPingOk)) || Die "qemu guest agent did not answer ${pingTries} pings: the VM must run a golden image with the QEMU-GA service installed and running (configure--OS.ps1 -task 0x02 installs and verifies it); start the service or rebuild the image"

# Read-only validation: the guest's crash settings must already match crash-control.json (the
# golden image configures them; nothing is changed or rebooted here).
typeset -a validatorArgArr=(-dataFile "${cfgArr[guestCtlFile]}")
typeset validation=''; validation="$(RunTimed 300 "${checkAgentArr[@]}" psfile "${cfgArr[validatorScript]}" \
  --companion "${cfgArr[crashControlFile]}" "${cfgArr[guestCtlFile]}" -- \
  "${validatorArgArr[@]}")" || Die "guest crash-setting validation failed${policyHint}: ${validation}"
# Accepted only as exactly one validate-crash-settings.ps1 JSON result that matches the golden image.
jq -se 'length == 1' <<<"${validation}" 1> /dev/null || Die "guest crash-setting validator did not return exactly one JSON document: ${validation}"
jq -e '.script == "validate-crash-settings.ps1" and .action == "validated" and .ok == true and
  .matchesRecommended == true and .current.AutoReboot == 0 and .pageFile.adequate == true' <<<"${validation}" 1> /dev/null || \
  Die "guest crash settings do not match the golden image (nothing was changed; rebuild or fix the golden image): $(jq -c '{mismatches,pageFile}' <<<"${validation}" || printf '%s' "${validation}")"

typeset guestChecks=''; guestChecks="$(RunTimed 60 "${checkAgentArr[@]}" exec powershell.exe -NoProfile -Command \
  "\$r=[ordered]@{windows=(Test-Path 'C:\Windows');dumpParent=(Test-Path 'C:\Windows');notMyFault=(Test-Path 'C:\Temp\nmf\notmyfaultc64.exe')}; \$r|ConvertTo-Json -Compress")" || Die 'guest diagnostic path verification failed'
jq -e '.windows == true and .dumpParent == true' <<<"${guestChecks}" 1> /dev/null || Die 'required guest dump paths are missing'
# --require-trigger: the operator provisions NotMyFault on the guest beforehand; preflight only checks that it is present.
((cfgArr[isTriggerRequired] == 0)) || jq -e '.notMyFault == true' <<<"${guestChecks}" 1> /dev/null || Die 'reviewed NotMyFault binary is missing'

# Pre-crash inventory: records an existing MEMORY.DMP so post-crash comparison can identify a new one.
typeset inventory=''; inventory="$(RunTimed 60 "${checkAgentArr[@]}" exec powershell.exe -NoProfile -Command \
  "\$p=@('C:\Windows\MEMORY.DMP'); \$r=@(\$p|? {Test-Path \$_}|% {\$i=Get-Item \$_; [ordered]@{path=\$i.FullName;size=\$i.Length;mtime=([DateTimeOffset]\$i.LastWriteTimeUtc).ToUnixTimeSeconds()}}); ConvertTo-Json -InputObject \$r -Compress")" || Die 'cannot inventory pre-existing guest dumps'
# Exactly one JSON document: null (no dump) is recorded as []; otherwise an array of {path, size, mtime} records.
inventory="$(jq -cse 'select(length == 1) | .[0] | if . == null then [] else . end | select(type == "array" and all(.[]; (.path|type)=="string" and (.size|type)=="number" and (.mtime|type)=="number"))' <<<"${inventory}")" || Die 'guest dump inventory is invalid'

phase=metadata
# Schema version 2: defines all fields expected by bsod-watcher.sh and extract--guest-os--crash-info.sh.
# String fields come from metaArr through $ARGS.named; jq refuses to write a document with a missing top-level field.
metaArr+=([runId]="${cfgArr[runId]}" [outputDir]="${cfgArr[outDir]}" [namespace]="${cfgArr[ns]}" [vm]="${cfgArr[vm]}"
    [memoryDumpPvc]="${cfgArr[memoryPvc]}" [snapshotClass]="${cfgArr[snapClass]}" [recoveryImage]="${cfgArr[recoveryImage]}"
    [mountKind]="${cfgArr[evidenceKind]}" [mountId]="${cfgArr[evidenceId]}")
typeset -a metaArgArr=()
for key in "${!metaArr[@]}"; do metaArgArr+=(--arg "${key}" "${metaArr[${key}]}"); done
typeset armedEpoch=''; armedEpoch="$(date -u +%s)"
typeset temporary="${cfgArr[metadataFile]}.tmp"
jq -ne "${metaArgArr[@]}" --argjson armedEpoch "${armedEpoch}" --argjson inventory "${inventory}" \
  --argjson evidenceMount "${evidenceMount}" \
  '$ARGS.named | {schema:2,runId,outputDir,namespace,vm,launcherPod,domain,node,
    guestPvc,diskName,diskTarget,memoryDumpPvc,snapshotClass,storageClass,storageProvisioner,
    storageSize,volumeMode,recoveryImage,recoveryImageContract:"bash+guestfish-v1",
    armedEpoch,preCrashInventory:.inventory,
    evidenceMount:(.evidenceMount + {kind:.mountKind,id:.mountId})} | select(all(.[]; . != null))' > "${temporary}" || { rm -f "${temporary}"; Die 'metadata document is incomplete'; }
chmod 0600 "${temporary}"; mv -f "${temporary}" "${cfgArr[metadataFile]}"

: "preflight-rhov: OK: ${cfgArr[ns]}/${cfgArr[vm]}; run=${cfgArr[runId]}; disk=${metaArr[diskTarget]}/${metaArr[diskName]}; PVC=${metaArr[guestPvc]}; evidence=${cfgArr[evidenceRoot]} (${cfgArr[evidenceId]})"

true
