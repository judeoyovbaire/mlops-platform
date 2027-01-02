#!/bin/bash
set -euo pipefail

# Kyverno policy tests - see tests/policies/*/kyverno-test.yaml.
#
# Two generated fixtures:
# - audit-unsigned-images is extracted from image-signature-policy.yaml so the
#   CLI never executes its file-mate verify-image-signatures (live
#   cosign/Rekor verification - not hermetic).
# - the ClusterPolicies that Terraform applies (modules/aws-platform/kyverno.tf)
#   are extracted from their heredocs, so the pod rules are tested as written.
#   They are rendered twice, because the registry list ends with one Terraform
#   expression, local.session_registry_entry: once with it empty (pod-rules,
#   the default), and once with the two entries it adds for the fixture
#   repository in tests/policies/session-registry/repository-url
#   (session-registry).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
POLICY_TESTS="${PROJECT_ROOT}/tests/policies"

command -v kyverno >/dev/null || {
    echo "kyverno CLI not found (brew install kyverno / kyverno/action-install-cli)" >&2
    exit 1
}

# Extract the audit policy from the shared file.
mkdir -p "${POLICY_TESTS}/image-audit/rendered" "${POLICY_TESTS}/pod-rules/rendered" \
    "${POLICY_TESTS}/session-registry/rendered"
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

# The policies in kyverno.tf: every `yaml_body = <<-YAML ... YAML` heredoc.
import re
import textwrap

src = f"{root}/infrastructure/terraform/modules/aws-platform/kyverno.tf"
dst = f"{root}/tests/policies/pod-rules/rendered/policies.yaml"
with open(src) as f:
    terraform = f.read()
bodies = re.findall(r"yaml_body = <<-YAML\n(.*?)\n\s*YAML\n", terraform, flags=re.S)
manifests = len(re.findall(r'^resource "kubectl_manifest"', terraform, flags=re.M))
assert len(bodies) == manifests, (
    f"{manifests} kubectl_manifest resources in {src} but {len(bodies)} `<<-YAML` heredocs: "
    "a policy written another way would go untested"
)

# One Terraform expression is allowed in the heredocs, and only at the end of
# the three registry lists: the session repository entry, empty by default.
# Anything else would be tested here as text Terraform never applies.
TOKEN = "${local.session_registry_entry}"
assert all("${" not in body.replace(TOKEN, "") and "%{" not in body for body in bodies), (
    f"Terraform interpolation in a policy heredoc other than {TOKEN}"
)
with_token = [body for body in bodies if TOKEN in body]
assert len(with_token) == 1 and "name: restrict-image-registries" in with_token[0], (
    f"{TOKEN} belongs to restrict-image-registries only"
)
assert with_token[0].count(TOKEN) == 3 and with_token[0].count(TOKEN + '"\n') + with_token[
    0
].endswith(TOKEN + '"') == 3, f"{TOKEN} must end each of the three registry lists"

# What the local renders to must be what is substituted below: read its two
# entries from kyverno.tf and put the fixture URL where the output goes.
URL_EXPRESSION = "${var.eks.session_image_repository_url}"
local = re.search(r'session_registry_entry = .*? \? "" : "([^"\n]*)"\n', terraform)
assert local, f"local.session_registry_entry not found in {src}"
assert local.group(1).replace(URL_EXPRESSION, "").find("${") == -1, local.group(1)
with open(f"{root}/tests/policies/session-registry/repository-url") as f:
    fixture_url = f.read().strip()
session_entry = local.group(1).replace(URL_EXPRESSION, fixture_url)


def render(entry):
    return [yaml.safe_load(textwrap.dedent(body.replace(TOKEN, entry))) for body in bodies]


policies = render("")
names = {policy["metadata"]["name"] for policy in policies}
expected = {
    "require-resource-limits",
    "disallow-latest-tag",
    "require-mlops-labels",
    "restrict-image-registries",
    "disallow-privileged-containers",
}
assert names == expected, f"policies in {src} changed: {sorted(names ^ expected)}"
with open(dst, "w") as f:
    yaml.safe_dump_all(policies, f, sort_keys=False)
with open(f"{root}/tests/policies/session-registry/rendered/policies.yaml", "w") as f:
    yaml.safe_dump_all(render(session_entry), f, sort_keys=False)

# The CLI drops a result row whose resource does not exist and still exits 0,
# so a renamed fixture would remove coverage silently. Every name a test file
# expects must be a resource in its fixture files.
import glob
import os

for test_file in sorted(glob.glob(f"{root}/tests/policies/*/kyverno-test.yaml")):
    with open(test_file) as f:
        test = yaml.safe_load(f)
    present = set()
    for resource_file in test["resources"]:
        with open(os.path.join(os.path.dirname(test_file), resource_file)) as f:
            present |= {doc["metadata"]["name"] for doc in yaml.safe_load_all(f) if doc}
    wanted = {name for row in test["results"] for name in row["resources"]}
    missing = sorted(wanted - present)
    assert not missing, f"{test_file} expects resources its fixtures do not have: {missing}"
EOF

kyverno test "${POLICY_TESTS}/model-registry"
kyverno test "${POLICY_TESTS}/image-audit"
kyverno test "${POLICY_TESTS}/image-tags"
kyverno test "${POLICY_TESTS}/pod-rules"
kyverno test "${POLICY_TESTS}/service-type"
kyverno test "${POLICY_TESTS}/session-registry"

echo "All policy tests passed"
