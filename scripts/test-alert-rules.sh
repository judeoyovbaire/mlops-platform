#!/bin/bash
set -euo pipefail

# promtool tests for the alert rules - see tests/alerts/*_test.yaml.
#
# The rules live in a PrometheusRule manifest, which promtool does not read,
# so they are extracted into tests/alerts/rendered/rules.yaml first. promtool
# runs from the Prometheus image unless it is on the PATH.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
ALERT_TESTS="${PROJECT_ROOT}/tests/alerts"
# The pin is in the workflow, where Renovate updates it; CI passes it in.
WORKFLOW="${PROJECT_ROOT}/.github/workflows/ci-cd.yaml"
PROMETHEUS_VERSION="${PROMETHEUS_VERSION:-$(sed -n 's/^ *PROMETHEUS_VERSION: *"\(.*\)"$/\1/p' "$WORKFLOW")}"
: "${PROMETHEUS_VERSION:?no PROMETHEUS_VERSION in ${WORKFLOW}}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

mkdir -p "${ALERT_TESTS}/rendered"
"$PYTHON_BIN" - "$PROJECT_ROOT" <<'PY'
import sys

import yaml

root = sys.argv[1]
src = f"{root}/infrastructure/kubernetes/monitoring.yaml"
dst = f"{root}/tests/alerts/rendered/rules.yaml"
with open(src) as f:
    rules = [d for d in yaml.safe_load_all(f) if d and d.get("kind") == "PrometheusRule"]
assert rules, f"no PrometheusRule in {src}"
groups = [group for rule in rules for group in rule["spec"]["groups"]]
with open(dst, "w") as f:
    yaml.safe_dump({"groups": groups}, f, sort_keys=False)
PY

tests=()
for file in "${ALERT_TESTS}"/*_test.yaml; do
    tests+=("$(basename "$file")")
done

if command -v promtool >/dev/null; then
    (cd "$ALERT_TESTS" && promtool check rules rendered/rules.yaml && promtool test rules "${tests[@]}")
    exit
fi
for runtime in docker podman; do
    if command -v "$runtime" >/dev/null; then
        image="quay.io/prometheus/prometheus:${PROMETHEUS_VERSION}"
        run=("$runtime" run --rm -v "${ALERT_TESTS}:/work:ro" -w /work --entrypoint promtool "$image")
        "${run[@]}" check rules rendered/rules.yaml
        "${run[@]}" test rules "${tests[@]}"
        exit
    fi
done
echo "promtool, docker or podman is needed" >&2
exit 1
