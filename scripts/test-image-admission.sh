#!/bin/bash
set -euo pipefail

# Would the cluster admit these images? Runs verify-image-signatures, as
# written in image-signature-policy.yaml, with the Kyverno CLI against the
# registry and Sigstore: the same verifier the admission controller uses,
# which `cosign verify` is not. On 2026-12-31 the build's cosign check passed
# for an image the cluster then refused (docs/evidence/session-2026-12-31,
# finding 1).
#
#   scripts/test-image-admission.sh                  # the images the manifests pin
#   scripts/test-image-admission.sh ghcr.io/...@sha256:...   # these instead
#
# Two checks, and both must hold:
#   1. every image passes the policy;
#   2. every image is REFUSED, with the verifier's own message about the
#      signer, by a copy of the policy that trusts another workflow. A verifier that stopped checking the signer would admit it,
#      and a network error does not carry that message.
#
# Needs the network (ghcr.io, Sigstore) and the Kyverno CLI at the cluster's
# version. Not part of test-policies.sh, which stays hermetic.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
# POLICY can point at another copy, to try a change or to see an old one fail.
POLICY="${POLICY:-${PROJECT_ROOT}/infrastructure/kubernetes/governance/image-signature-policy.yaml}"
REPO_PATH='ghcr\.io/judeoyovbaire/mlops-platform/[a-z0-9-]+'
TAG='[A-Za-z0-9_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*'
DIGEST='sha256:[a-f0-9]{64}'
# A tag, a digest or both: never a bare name, which would mean :latest.
REPO_IMAGE="${REPO_PATH}(:${TAG}(@${DIGEST})?|@${DIGEST})"
TRUSTED='build-sign-publish\.yaml@refs/heads/main'
# What the verifier says when nothing attached is signed by the trusted
# identity: the first from the bundle path, the second from the old .sig path.
REFUSAL='no matching signatures|subject mismatch'
ATTEMPTS="${ATTEMPTS:-3}"

command -v kyverno >/dev/null || {
    echo "kyverno CLI not found (brew install kyverno / kyverno/action-install-cli)" >&2
    exit 1
}

images=()
if [[ $# -gt 0 ]]; then
    images=("$@")
else
    # The `image:` lines of the manifests a session applies, not prose or
    # comments that happen to name an image.
    while IFS= read -r image; do
        images+=("${image}")
    done < <(grep -rhE --include='*.yaml' --include='*.yml' '^[[:space:]-]*image:[[:space:]]' \
        "${PROJECT_ROOT}/examples" "${PROJECT_ROOT}/infrastructure/kubernetes" |
        grep -oE "${REPO_PATH}[^[:space:]\"']*" | sort -u)
fi
if [[ ${#images[@]} -eq 0 ]]; then
    echo "no image to check" >&2
    exit 1
fi

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

n=0
for image in "${images[@]}"; do
    if ! [[ "${image}" =~ ^${REPO_IMAGE}$ ]]; then
        echo "not one of this repository's images with a tag or a digest: ${image}" >&2
        exit 1
    fi
    n=$((n + 1))
    cat >"${WORK}/pod-${n}.yaml" <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: admission-probe-${n}
  namespace: mlops
spec:
  containers:
    - name: probe
      image: ${image}
EOF
done

# The copy that trusts another workflow: only the subject line changes, and
# it has to change.
sed -E "s#^([[:space:]]*subject:.*)${TRUSTED}#\1some-other-workflow.yaml@refs/heads/main#" \
    "${POLICY}" >"${WORK}/other-signer.yaml"
if cmp -s "${POLICY}" "${WORK}/other-signer.yaml"; then
    echo "no 'subject:' line in the policy names the build workflow; update this script with the policy" >&2
    exit 1
fi

# kyverno apply exits 0 only if no rule failed for any resource.
apply() {
    kyverno apply "$1" --resource "$2" --registry
}

failed=0
for i in $(seq 1 "${n}"); do
    image="${images[$((i - 1))]}"
    pod="${WORK}/pod-${i}.yaml"

    admitted=false
    for attempt in $(seq 1 "${ATTEMPTS}"); do
        if apply "${POLICY}" "${pod}" >"${WORK}/out-${i}.txt" 2>&1; then
            admitted=true
            break
        fi
        # A refusal and a network error both exit non-zero; try again before
        # calling it a refusal.
        if [[ "${attempt}" -lt "${ATTEMPTS}" ]]; then sleep $((attempt * 10)); fi
    done
    if [[ "${admitted}" != true ]]; then
        echo "REFUSED  ${image}"
        sed 's/^/    /' "${WORK}/out-${i}.txt"
        failed=1
        continue
    fi

    # The negative: it must be refused, and for the signer. Anything else
    # (a timeout, a missing digest) is tried again and then reported as
    # unclear, never counted as a refusal.
    verdict=unclear
    for attempt in $(seq 1 "${ATTEMPTS}"); do
        if apply "${WORK}/other-signer.yaml" "${pod}" >"${WORK}/neg-${i}.txt" 2>&1; then
            verdict=admitted
            break
        fi
        if grep -q "verify-image-signatures" "${WORK}/neg-${i}.txt" &&
            grep -qE "${REFUSAL}" "${WORK}/neg-${i}.txt"; then
            verdict=refused
            break
        fi
        if [[ "${attempt}" -lt "${ATTEMPTS}" ]]; then sleep $((attempt * 10)); fi
    done
    case "${verdict}" in
        refused)
            echo "admitted ${image} (and refused under another signer)"
            ;;
        admitted)
            echo "NOT CHECKED  ${image}: admitted by a policy that trusts another workflow"
            failed=1
            ;;
        *)
            echo "UNCLEAR  ${image}: the other-signer policy failed, but not for the signer"
            sed 's/^/    /' "${WORK}/neg-${i}.txt"
            failed=1
            ;;
    esac
done

exit "${failed}"
