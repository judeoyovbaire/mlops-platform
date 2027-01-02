"""NetworkPolicy invariants that can be checked without a cluster.

Enforcement is on by default (enable_network_policy in modules/eks). These
tests hold the properties the design depends on, so that a session tests the
cluster and not a typo:

- the VPC range written into the baseline equals the one Terraform creates;
- nothing in the baseline opens HTTPS to everywhere for the pods that must not
  reach the Hugging Face Hub (JDH-401);
- every vLLM example says where its weights come from, because a pod with no
  such label gets DNS and nothing else.
"""

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICIES = REPO_ROOT / "infrastructure/kubernetes/network-policies.yaml"
EKS_VARIABLES = REPO_ROOT / "infrastructure/terraform/modules/eks/variables.tf"
DEV_VARIABLES = REPO_ROOT / "infrastructure/terraform/environments/aws/dev/variables.tf"
WEIGHTS_TF = REPO_ROOT / "infrastructure/terraform/modules/aws-platform/weights.tf"
EXAMPLES = REPO_ROOT / "examples/llm-inference"
SOURCE_LABEL = "mlops.io/weights-source"


def policies(namespace: str | None = None) -> list[dict[str, Any]]:
    docs = [d for d in yaml.safe_load_all(POLICIES.read_text()) if d]
    assert all(d["kind"] == "NetworkPolicy" for d in docs)
    return [d for d in docs if namespace is None or d["metadata"]["namespace"] == namespace]


def vpc_cidr_default(path: Path) -> str:
    match = re.search(r'variable "vpc_cidr" \{.*?default\s*=\s*"([^"]+)"', path.read_text(), re.S)
    assert match, f"vpc_cidr default not found in {path}"
    return match.group(1)


def selects(policy: dict[str, Any], labels: dict[str, str]) -> bool:
    selector = policy["spec"].get("podSelector") or {}
    for key, value in (selector.get("matchLabels") or {}).items():
        if labels.get(key) != value:
            return False
    for expression in selector.get("matchExpressions") or []:
        assert expression["operator"] == "Exists", "extend selects() for this operator"
        if expression["key"] not in labels:
            return False
    return True


def predictor_labels(file_name: str) -> dict[str, dict[str, str]]:
    """Pod labels of each InferenceService predictor, as KServe would set them."""
    found = {}
    for doc in yaml.safe_load_all((EXAMPLES / file_name).read_text()):
        if doc and doc["kind"] == "InferenceService":
            name = doc["metadata"]["name"]
            labels = dict(doc["spec"]["predictor"].get("labels") or {})
            labels["serving.kserve.io/inferenceservice"] = name
            found[name] = labels
    return found


def test_the_vpc_range_in_the_baseline_is_the_one_terraform_creates() -> None:
    cidrs = set(re.findall(r"cidr:\s*(\S+)", POLICIES.read_text()))
    assert cidrs == {vpc_cidr_default(EKS_VARIABLES)}
    assert vpc_cidr_default(DEV_VARIABLES) == vpc_cidr_default(EKS_VARIABLES)


def test_no_rule_has_an_empty_peer_list() -> None:
    """`to: []` and `from: []` mean "everywhere" to the API server; the AWS
    documentation does not say how the VPC CNI agent reads them. A rule that
    means everywhere leaves the key out."""
    for policy in policies():
        for direction, key in (("egress", "to"), ("ingress", "from")):
            for rule in policy["spec"].get(direction) or []:
                assert rule.get(key) != [], f"{policy['metadata']['name']}: empty {key}"


def test_mlops_default_egress_is_dns_only() -> None:
    (default,) = [p for p in policies("mlops") if p["metadata"]["name"] == "default-deny-egress"]
    assert default["spec"]["podSelector"] == {}
    (rule,) = default["spec"]["egress"]
    assert {port["port"] for port in rule["ports"]} == {53}
    assert rule["to"], "the DNS rule must name the cluster DNS pods"


def test_hub_services_get_https_and_the_s3_services_do_not() -> None:
    def open_https(labels: dict[str, str]) -> list[str]:
        """Baseline policies in mlops that give these labels HTTPS to everywhere."""
        names = []
        for policy in policies("mlops"):
            if not selects(policy, labels):
                continue
            for rule in policy["spec"].get("egress") or []:
                ports = {port["port"] for port in rule.get("ports") or []}
                everywhere = "to" not in rule or any(
                    (peer.get("ipBlock") or {}).get("cidr") == "0.0.0.0/0" for peer in rule["to"]
                )
                if everywhere and (not ports or 443 in ports):
                    names.append(policy["metadata"]["name"])
        return names

    hub = predictor_labels("kserve-vllm.yaml")
    assert len(hub) == 3
    for name, labels in hub.items():
        assert labels.get(SOURCE_LABEL) == "hub", name
        assert open_https(labels) == ["allow-weights-from-hub"], name

    staged = predictor_labels("kserve-vllm-s3.yaml")
    assert sorted(staged) == sorted(f"{name}-s3" for name in hub)
    for name, labels in staged.items():
        assert labels.get(SOURCE_LABEL) == "s3", name
        assert open_https(labels) == [], name


def test_the_s3_policy_never_has_an_empty_peer_list() -> None:
    """The STS rule is added only when the endpoint exists: with no addresses
    its `to` would be empty, which allows every destination."""
    text = WEIGHTS_TF.read_text()
    assert '"mlops.io/weights-source" = "s3"' in text
    assert "length(var.eks.sts_endpoint_ips) > 0 ? [local.weights_egress_sts] : []" in text
    assert "condition     = length(var.eks.s3_cidr_blocks) > 0" in text


def test_the_mlops_dns_rule_names_the_cluster_dns_service() -> None:
    """The VPC CNI allows a Service address only when the rule's pod selector
    matches the Service's selector; kube-dns selects on k8s-app: kube-dns."""
    (default,) = [p for p in policies("mlops") if p["metadata"]["name"] == "default-deny-egress"]
    (peer,) = default["spec"]["egress"][0]["to"]
    assert peer["podSelector"] == {"matchLabels": {"k8s-app": "kube-dns"}}
    assert peer["namespaceSelector"] == {
        "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
    }


def test_the_bench_jobs_can_reach_every_example_service() -> None:
    """A Job calls a predictor through its Service. KServe's Service selects on
    app: isvc.<name>-predictor, and only a peer with exactly that label makes
    the VPC CNI allow the Service address."""
    (bench,) = [p for p in policies("mlops") if p["metadata"]["name"] == "allow-bench-egress"]
    (rule,) = bench["spec"]["egress"]
    peers = [peer["podSelector"].get("matchLabels") for peer in rule["to"]]
    names = [*predictor_labels("kserve-vllm.yaml"), *predictor_labels("kserve-vllm-s3.yaml")]
    assert len(names) == 6  # three from the Hub, and each again from S3
    for name in names:
        assert {"app": f"isvc.{name}-predictor"} in peers, name


def test_enforcement_is_on_by_default_everywhere_it_is_set() -> None:
    """Terraform's two variables and the deploy workflow agree that it is on.

    A push or a pull request has no inputs, so the workflow's fallback is what
    the plan job uses there; an unticked input arrives as the string 'false',
    which the `||` keeps.
    """
    for path in (EKS_VARIABLES, DEV_VARIABLES):
        text = path.read_text()
        block = text[text.index('variable "enable_network_policy"') :]
        block = block[: block.index("\n}\n")]
        assert re.search(r"^\s*default\s*=\s*true\s*$", block, re.M), path

    workflow_text = (REPO_ROOT / ".github/workflows/ci-cd.yaml").read_text()
    workflow = yaml.safe_load(workflow_text)
    # PyYAML reads the key `on` as True.
    dispatch = workflow.get("on", workflow.get(True))["workflow_dispatch"]
    assert dispatch["inputs"]["network_policy"]["default"] is True
    expression = "${{ github.event.inputs.network_policy || 'true' }}"
    jobs = [
        name
        for name, job in workflow["jobs"].items()
        if "TF_VAR_enable_network_policy" in (job.get("env") or {})
    ]
    assert len(jobs) == 2, jobs
    for name in jobs:
        assert workflow["jobs"][name]["env"]["TF_VAR_enable_network_policy"] == expression, name
