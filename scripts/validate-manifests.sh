#!/bin/bash
set -euo pipefail

# kubeconform over the manifests ArgoCD syncs. The validate-kubernetes CI job
# and the kubeconform pre-commit hook both call this, so the flags are in one
# place.
#
# With no arguments it checks every manifest under infrastructure/kubernetes
# and infrastructure/argocd; with arguments it checks those files (pre-commit
# passes the staged ones).
#
# Schemas come from raw.githubusercontent.com, which fails now and then.
# Two things make that less likely to fail the check:
#   - downloaded schemas are kept in KUBECONFORM_CACHE (CI saves that
#     directory between runs), and all files go to one kubeconform process
#     instead of one per file. This cuts the requests but does not end them:
#     for a custom resource kubeconform asks the default location first on
#     every run, and that 404 is not cached;
#   - a run whose only problem is a failed download is retried. Schemas that
#     did arrive are in the cache by then, so each attempt asks for less.
# A manifest that is invalid fails at once, without a retry.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

# Tracks the EKS cluster_version (default in environments/aws/dev/variables.tf
# and modules/eks/variables.tf) so removed APIs fail here, not at apply.
# tests/unit/test_validate_manifests.py holds the two together.
KUBERNETES_VERSION="1.37.0"
CRD_SCHEMAS='https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
# Kinds that are not validated.
SKIP_KINDS="ClusterPolicy,InferenceService,ServiceMonitor,PodMonitor,PrometheusRule"

CACHE_DIR="${KUBECONFORM_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/kubeconform}"
ATTEMPTS="${KUBECONFORM_ATTEMPTS:-4}"
RETRY_WAIT="${KUBECONFORM_RETRY_WAIT:-10}"

command -v kubeconform >/dev/null || {
  echo "kubeconform is not on PATH (brew install kubeconform)" >&2
  exit 127
}

files=()
if [ "$#" -gt 0 ]; then
  files=("$@")
else
  while IFS= read -r f; do
    files+=("$f")
  done < <(
    cd "$PROJECT_ROOT" &&
      find infrastructure/kubernetes infrastructure/argocd \
        \( -name '*.yaml' -o -name '*.yml' \) \
        -not -name 'kustomization.yaml' -not -name 'kustomization.yml' | sort
  )
  cd "$PROJECT_ROOT"
fi
[ "${#files[@]}" -gt 0 ] || {
  echo "no manifests to validate" >&2
  exit 1
}

mkdir -p "$CACHE_DIR"

attempt=1
while :; do
  rc=0
  out="$(kubeconform -strict -summary \
    -kubernetes-version "$KUBERNETES_VERSION" \
    -cache "$CACHE_DIR" \
    -schema-location default \
    -schema-location "$CRD_SCHEMAS" \
    -skip "$SKIP_KINDS" \
    "${files[@]}" 2>&1)" || rc=$?

  if [ "$rc" -eq 0 ]; then
    printf '%s\n' "$out"
    exit 0
  fi
  # Retry only when every reported problem is a failed download: kubeconform
  # says "failed downloading schema" when its own retries run out and "error
  # while downloading schema" for an HTTP status it does not retry.
  problems="$(grep -v '^Summary:' <<<"$out" || true)"
  if [ "$attempt" -ge "$ATTEMPTS" ] ||
    [ -z "$problems" ] ||
    grep -Eqv 'failed downloading schema|error while downloading schema' <<<"$problems"; then
    printf '%s\n' "$out"
    echo "kubeconform failed. Schema cache: ${CACHE_DIR} (delete it if a cached schema is damaged)" >&2
    exit "$rc"
  fi
  wait_s=$((RETRY_WAIT * attempt))
  echo "kubeconform: schema download failed (attempt ${attempt} of ${ATTEMPTS}), retrying in ${wait_s}s" >&2
  sleep "$wait_s"
  attempt=$((attempt + 1))
done
