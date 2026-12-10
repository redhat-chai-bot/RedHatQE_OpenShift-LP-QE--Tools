#!/usr/bin/env bats

load test-helper

@test "host-signals related bugcheck codes resolve in bugcheck-codes.json" {
  missing=$(python3 -c "
import json
signals = json.load(open('$DATA_DIR/host-signals.json'))['kernelLogSignals']
codes = set(json.load(open('$DATA_DIR/bugcheck-codes.json'))['codes'])
bad = [s['relatedBugCheck'] for s in signals
       if s.get('relatedBugCheck') and s['relatedBugCheck'] not in codes]
print(len(bad))
")
  [ "$missing" -eq 0 ]
}

@test "host-signals patterns and enlightenment entries are usable" {
  while IFS= read -r pattern; do
    printf '' | grep -P "$pattern" >/dev/null 2>&1 || [ "$?" -le 1 ]
  done < <(jq -r '.kernelLogSignals[].pattern' "$DATA_DIR/host-signals.json")

  bad=$(jq '[.hypervEnlightenments[] |
    select(.name == null or .element == null or .risk == null)] | length' "$DATA_DIR/host-signals.json")
  [ "$bad" -eq 0 ]
}

@test "spec templates keep a manual, passive test VM with Secure Boot and no committed Secret" {
  spec="$REPO_ROOT/src/spec"
  # Manual start (preflight-rhov.sh requires it), Secure Boot with SMM, and the static panic device.
  grep -qxF '  runStrategy: Manual' "$spec/vm-spec.yaml"
  grep -qxF '              secureBoot: true' "$spec/vm-spec.yaml"
  grep -qxF '          smm: {}' "$spec/vm-spec.yaml"
  grep -qxF '          - model: isa' "$spec/vm-spec.yaml"
  # No first-boot script, credential volume, duplicate root-disk template, claim adoption or committed Secret.
  typeset forbidden='cloudInit|sysprep|accessCredentials|dataVolumeTemplates|allowClaimAdoption|^kind: Secret'
  [ "$(cat "$spec"/*.yaml | grep -ciE "$forbidden" || true)" -eq 0 ]
}

# shellcheck disable=SC2016 # The manifests' ${...} placeholders are matched literally, so single quotes are intended.
@test "spec templates reference each other: the VM boots dv.yaml, which clones source-dv.yaml in one namespace" {
  spec="$REPO_ROOT/src/spec"
  grep -qxF '  name: ${VM_NAME}-root-disk' "$spec/dv.yaml"
  grep -qxF '          name: ${VM_NAME}-root-disk' "$spec/vm-spec.yaml"
  grep -qxF '  name: ${SOURCE_DV}' "$spec/source-dv.yaml"
  grep -qxF '      name: ${SOURCE_DV}' "$spec/dv.yaml"
  typeset file=''
  for file in source-dv.yaml dv.yaml vm-spec.yaml; do
    [ "$(grep -c '^  namespace: ${NAMESPACE}$' "$spec/$file")" -eq 1 ]
  done
  # The S3 location and its credentials Secret are placeholders only.
  grep -qxF '      secretRef: ${S3_SECRET_REF}' "$spec/source-dv.yaml"
  grep -qxF '      url: ${S3_IMAGE_URL}' "$spec/source-dv.yaml"
}
