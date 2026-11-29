#!/bin/bash
set -euo pipefail

# Kyverno policy tests - see tests/policies/*/kyverno-test.yaml.
#
# One generated fixture: audit-unsigned-images is extracted from
# image-signature-policy.yaml so the CLI never executes its file-mate
# verify-image-signatures (live cosign/Rekor verification - not hermetic).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
POLICY_TESTS="${PROJECT_ROOT}/tests/policies"

command -v kyverno >/dev/null || {
    echo "kyverno CLI not found (brew install kyverno / kyverno/action-install-cli)" >&2
    exit 1
}

# Extract the audit policy from the shared file.
mkdir -p "${POLICY_TESTS}/image-audit/rendered"
PYTHON_BIN="${PYTHON_BIN:-python3}"
"$PYTHON_BIN" - "$PROJECT_ROOT" <<'EOF'
import sys

import yaml

root = sys.argv[1]
src = f"{root}/infrastructure/kubernetes/governance/image-signature-policy.yaml"
dst = f"{root}/tests/policies/image-audit/rendered/audit-policy.yaml"

with open(src) as f:
    docs = [d for d in yaml.safe_load_all(f) if d]
audit = [d for d in docs if d["metadata"]["name"] == "audit-unsigned-images"]
assert audit, f"audit-unsigned-images not found in {src}"
with open(dst, "w") as f:
    yaml.safe_dump(audit[0], f, sort_keys=False)
EOF

kyverno test "${POLICY_TESTS}/model-registry"
kyverno test "${POLICY_TESTS}/image-audit"
kyverno test "${POLICY_TESTS}/image-tags"

echo "All policy tests passed"
