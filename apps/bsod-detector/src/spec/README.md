# Test VM Manifests

Templates for one disposable Windows test VM on OpenShift Virtualization (KubeVirt) that the BSOD detector watches
passively: nothing here starts a crash, runs a first-boot script or adds remote access. Paths are relative to
`apps/bsod-detector/`. No script in this repository applies these files; they are rendered with `envsubst` and applied
by an operator.

Adapted from the public manifests at
[amp-rh/OpenShift-LP-QE--Tools@318c194](https://github.com/amp-rh/OpenShift-LP-QE--Tools/tree/318c19447b7df6f54d0d20bb980fdf0b8ea3f83e/apps/bsod-detector/src/spec).
Changes from that source:
- The cloud-init Secret and the VM's cloud-init disk are left out: there is no first-boot script and no SSH key
  provisioning. Guest settings come from the golden image (see [Golden image](#golden-image)).
- `dv.yaml` is the only definition of the root disk; the VM refers to it by name and has no `dataVolumeTemplates`.
  The claim-adoption annotation is removed, so the clone never takes over an existing PVC of the same name.
- Secure Boot is on by default.
- Credentials are never handled here: the S3 Secret is created outside this repository.

## Files

| File | Resource | Purpose |
|---|---|---|
| `namespace.yaml` | `Namespace` | The namespace, with Pod Security labels (`enforce: baseline`, `audit`/`warn: restricted`). |
| `source-dv.yaml` | CDI `DataVolume` | Imports the Windows golden image (QCOW2) from S3 into a Block-mode PVC. |
| `dv.yaml` | CDI `DataVolume` | The VM root disk: a CSI clone of the source DataVolume. |
| `vm-spec.yaml` | KubeVirt `VirtualMachine` | The test VM: `runStrategy: Manual`, a static `isa` panic device, UEFI with Secure Boot, a masquerade pod network. |

## Prerequisites

- OpenShift Virtualization (KubeVirt) whose `VirtualMachine` API has `domain.devices.panicDevices`, and CDI.
- A storage class that provides Block-mode volumes and CSI cloning. The detector's preflight also requires a
  VolumeSnapshot class whose driver matches this storage class's provisioner (default
  `ocs-storagecluster-rbdplugin-snapclass`); see
  [`../scripts/bsod-pipeline/README.md`](../scripts/bsod-pipeline/README.md).
- A Windows golden image in an S3 bucket, prepared with `configure--OS.ps1` (see [Golden image](#golden-image)).
- Least-privilege, read-only credentials for that image, provisioned by your organization and kept in a Secret in the
  same namespace (see [S3 credentials](#s3-credentials)).
- `oc`, `virtctl` and `envsubst` (gettext) on the host.

## Golden image

These manifests do not configure the guest. Prepare the image once with
[`../scripts/guest/configure--OS.ps1`](../scripts/guest/README.md) (crash-dump settings, page file, and optionally the
VirtIO storage drivers and the QEMU guest agent) before you upload it to S3. The detector's preflight then checks these
settings read-only with `validate-crash-settings.ps1` and stops if they do not match.

Secure Boot is enabled in `vm-spec.yaml`. Its compatibility with your Windows image has not been verified on a live
cluster; check that the image boots with UEFI Secure Boot before relying on these templates.

## S3 credentials

Each organization provisions its own least-privilege, read-only credentials, scoped to the S3 image it needs (the object
or its prefix), through its approved secret-management process. Keep them outside this repository, in a Kubernetes
Secret in the namespace of the source DataVolume (`${NAMESPACE}`, where `source-dv.yaml` is created). CDI reads the
keys `accessKeyId` and `secretKey`.

The templates reference only the Secret's name: `S3_SECRET_REF` fills `spec.source.s3.secretRef` in `source-dv.yaml`.
Never put credential values in this repository, in `S3_IMAGE_URL` (only the image's object URL) or any other URL, or in
guest cloud-init or user data (these templates attach none).

Prefer letting your secret-management tooling create the Secret. To create it by hand, read each value from a file only
you can read, never type it on the command line, and delete the files afterwards:

```bash
oc create secret generic "${S3_SECRET_REF}" -n "${NAMESPACE}" \
  --from-file=accessKeyId=<path-to-access-key-id-file> --from-file=secretKey=<path-to-secret-key-file>
```

## Variables

| Variable | Used in | Description |
|---|---|---|
| `NAMESPACE` | all | Namespace (a lowercase DNS label, as the detector requires). |
| `VM_NAME` | `dv.yaml`, `vm-spec.yaml` | VM name (a lowercase DNS label); the root disk is `${VM_NAME}-root-disk`. |
| `SOURCE_DV` | `source-dv.yaml`, `dv.yaml` | Name of the imported source DataVolume. |
| `SOURCE_DV_SIZE` | `source-dv.yaml` | Size of the source volume, at least the image's virtual size. |
| `STORAGE_SIZE` | `dv.yaml` | Size of the root disk, at least `SOURCE_DV_SIZE`. |
| `STORAGE_CLASS` | `source-dv.yaml`, `dv.yaml` | Block-capable storage class with CSI clone support. |
| `S3_IMAGE_URL` | `source-dv.yaml` | Object URL of the QCOW2 golden image (no credentials). |
| `S3_SECRET_REF` | `source-dv.yaml` | Name of the Secret from [S3 credentials](#s3-credentials). |
| `CPU_CORES`, `CPU_SOCKETS`, `CPU_THREADS` | `vm-spec.yaml` | vCPU topology; keep sockets and threads at `1` and put the vCPU count in cores. |
| `VM_MEMORY` | `vm-spec.yaml` | Guest RAM, set as `resources.requests.memory`. |

Example values (adjust to your cluster):

```bash
export NAMESPACE=bsod-detector VM_NAME=win-bsod-vm SOURCE_DV=win-golden-dv
export SOURCE_DV_SIZE=200Gi STORAGE_SIZE=200Gi STORAGE_CLASS=ocs-storagecluster-ceph-rbd-virtualization
export S3_IMAGE_URL='https://<bucket>.s3.<region>.amazonaws.com/<path>/windows-golden.qcow2'
export S3_SECRET_REF=s3-credentials
export CPU_CORES=8 CPU_SOCKETS=1 CPU_THREADS=1 VM_MEMORY=16Gi
# Substitute only these names, so no other `$` text in a manifest is ever expanded.
SPEC_VARS='${NAMESPACE} ${VM_NAME} ${SOURCE_DV} ${SOURCE_DV_SIZE} ${STORAGE_SIZE} ${STORAGE_CLASS}'
SPEC_VARS+=' ${S3_IMAGE_URL} ${S3_SECRET_REF} ${CPU_CORES} ${CPU_SOCKETS} ${CPU_THREADS} ${VM_MEMORY}'
```

Sizing notes:
- Guest RAM is also the size of a full memory dump that the detector downloads after a crash, so larger values mean
  longer captures and more evidence storage. About 2 GiB per vCPU (for example 16Gi for 8 cores) is a reasonable start.
- `limits.memory` and `memory.guest` are deliberately unset: KubeVirt adds its own pod overhead on top of the request
  and there is no hard pod memory limit. The source template notes that a hard limit got the VM Pod OOM-killed while a
  crash-time memory dump was written. Account for this in namespace quotas.

## Apply

Run from `apps/bsod-detector/src/spec/`, in this order:

```bash
envsubst "${SPEC_VARS}" < namespace.yaml | oc apply -f -
# Create the S3 Secret now (see "S3 credentials").
envsubst "${SPEC_VARS}" < source-dv.yaml | oc apply -f -
oc wait --for=condition=Ready=True "dv/${SOURCE_DV}" -n "${NAMESPACE}" --timeout=15m
envsubst "${SPEC_VARS}" < dv.yaml | oc apply -f -
oc wait --for=condition=Ready=True "dv/${VM_NAME}-root-disk" -n "${NAMESPACE}" --timeout=15m
envsubst "${SPEC_VARS}" < vm-spec.yaml | oc apply -f -
```

Add `--dry-run=server` to an `oc apply` to have the cluster validate a rendered manifest without creating it.

The VM is created stopped. Start it without changing its run strategy, which must stay `Manual` for the detector's
preflight:

```bash
virtctl start "${VM_NAME}" -n "${NAMESPACE}"
```

Then run the detector against it as described in
[`../scripts/bsod-pipeline/README.md`](../scripts/bsod-pipeline/README.md), with `BSOD_DET__NAMESPACE` and
`BSOD_DET__VM__NAME` set to the same names.

## Notes

- All resources are namespaced; nothing here is cluster-scoped except the Namespace itself.
- The VM uses the pod network through masquerade and has no other network or remote-access configuration.
- The panic device lets Windows report a bug check to QEMU. `bsod-runner.sh` additionally tries a best-effort
  `pvpanic-pci` hot-add at run time, which some QEMU builds or machine types reject; that failure is not fatal.
- These templates have not been applied to a live cluster as part of this change.
