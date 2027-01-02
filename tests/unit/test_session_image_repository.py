"""The session ECR repository for the vLLM image (ADR-023), checked without a cloud.

The repository is off by default and has not been created on any account.
These tests hold what the design depends on: the resource is gated on one
variable and deleted with the cluster, the dev stack passes the variable and
exposes the URL, and the repository the Kyverno test admits has the path
Terraform would create. They do not show a pull from ECR, or a saving.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
EKS = REPO_ROOT / "infrastructure/terraform/modules/eks"
DEV = REPO_ROOT / "infrastructure/terraform/environments/aws/dev"
PLATFORM = REPO_ROOT / "infrastructure/terraform/modules/aws-platform"
POLICY_TEST = REPO_ROOT / "tests/policies/session-registry"
EXAMPLES = REPO_ROOT / "examples/llm-inference"
VARIABLE = "enable_session_image_repository"
# The account id AWS documentation uses as a placeholder. It is no one's
# account; the policy test needs a well-formed registry name.
PLACEHOLDER_ACCOUNT = "123456789012"


def _block(text: str, header: str) -> str:
    """The body of the top-level block that starts with `header`."""
    start = text.index(header)
    end = text.find("\n}\n", start)
    assert end != -1, header
    return text[start:end]


def _repository() -> str:
    return _block((EKS / "storage.tf").read_text(), 'resource "aws_ecr_repository" "vllm"')


def test_the_repository_is_created_only_when_asked_for() -> None:
    assert re.search(rf"count\s*=\s*var\.{VARIABLE} \? 1 : 0", _repository())
    text = "".join(p.read_text() for p in EKS.glob("*.tf"))
    assert text.count('resource "aws_ecr_repository"') == 1, "one repository, for one image"


def test_both_variables_default_to_off() -> None:
    for path in (EKS / "variables.tf", DEV / "variables.tf"):
        block = _block(path.read_text(), f'variable "{VARIABLE}"')
        assert re.search(r"type\s*=\s*bool", block), path
        assert re.search(r"default\s*=\s*false", block), path
        # Rules for claims: the description may not read as if this had run.
        assert re.search(r"not yet run", block, re.I), path
        assert "bootstrap" in block, f"{path}: the deploy role needs ecr: actions first"


def test_tags_are_immutable_and_images_scanned() -> None:
    block = _repository()
    assert re.search(r'image_tag_mutability\s*=\s*"IMMUTABLE"', block)
    assert re.search(r"scan_on_push\s*=\s*true", block)
    assert re.search(r'encryption_type\s*=\s*"AES256"', block)


def test_the_teardown_deletes_the_repository_with_its_images() -> None:
    """A repository with an image in it is not deleted without force_delete,
    and the session's destroy would stop there, as it did on full buckets."""
    assert re.search(r'force_delete\s*=\s*var\.environment != "prod"', _repository())
    assert "aws_ecr_lifecycle_policy" not in (EKS / "storage.tf").read_text()


def test_the_dev_stack_passes_the_variable_and_exposes_the_url() -> None:
    assert re.search(rf"{VARIABLE}\s*=\s*var\.{VARIABLE}\n", (DEV / "eks.tf").read_text())
    module_output = _block(
        (EKS / "outputs.tf").read_text(), 'output "session_image_repository_url"'
    )
    # Known at plan: built from the account, the region and the repository's
    # name, and null when the repository is off. Not the resource's
    # repository_url, which is unknown until apply.
    assert "var.enable_session_image_repository ?" in module_output and ": null" in module_output
    assert ".dkr.ecr.${data.aws_region.current.region}.amazonaws.com/" in module_output
    assert "aws_ecr_repository.vllm[0].name" in module_output
    assert ".repository_url" not in module_output
    dev_output = _block((DEV / "outputs.tf").read_text(), 'output "vllm_image_repository"')
    assert "module.eks.session_image_repository_url" in dev_output
    assert "session_image_repository_url" in (PLATFORM / "variables.tf").read_text()
    assert "var.eks.session_image_repository_url" in (PLATFORM / "kyverno.tf").read_text()


def test_the_policy_fixture_names_the_repository_terraform_would_create() -> None:
    name = re.search(r'\n\s*name\s*=\s*"([^"]+)"', _repository())
    assert name and name.group(1) == "${var.cluster_name}/vllm/vllm-openai"
    cluster = re.search(
        r'variable "cluster_name" \{.*?default\s*=\s*"([^"]+)"',
        (DEV / "variables.tf").read_text(),
        re.S,
    )
    assert cluster and cluster.group(1) == "mlops-platform-dev"
    url = (POLICY_TEST / "repository-url").read_text().strip()
    expected_path = name.group(1).replace("${var.cluster_name}", cluster.group(1))
    assert url == f"{PLACEHOLDER_ACCOUNT}.dkr.ecr.eu-west-1.amazonaws.com/{expected_path}"
    assert f"image: {url}:" in (POLICY_TEST / "resources/pods.yaml").read_text()


def test_the_policy_script_renders_the_session_case() -> None:
    script = (REPO_ROOT / "scripts/test-policies.sh").read_text()
    assert 'kyverno test "${POLICY_TESTS}/session-registry"' in script
    assert 'kyverno test "${POLICY_TESTS}/pod-rules"' in script
    assert "tests/policies/session-registry/repository-url" in script
    # The default rendering has the entry empty, so pod-rules still refuses ECR.
    assert 'policies = render("")' in script
    # With the repository off, an ECR image is still refused: it is among the
    # resources of a `fail` row for the registry rule.
    import yaml

    pod_rules = yaml.safe_load(
        (REPO_ROOT / "tests/policies/pod-rules/kyverno-test.yaml").read_text()
    )
    refused = {
        name
        for row in pod_rules["results"]
        if row["policy"] == "restrict-image-registries" and row["result"] == "fail"
        for name in row["resources"]
    }
    assert "ecr-image" in refused


def test_the_examples_carry_one_vllm_tag() -> None:
    """The copy step copies one image (scripts/copy-session-image.sh, which
    refuses two). Two tags in the examples would leave one of them to be
    pulled from Docker Hub, or refused."""
    references = set()
    for path in sorted(EXAMPLES.rglob("*.yaml")):
        references |= set(re.findall(r"image:\s*(\S*vllm/vllm-openai\S*)", path.read_text()))
    assert len(references) == 1, references
    (reference,) = references
    assert re.fullmatch(r"vllm/vllm-openai:v\d+\.\d+\.\d+", reference), reference


def test_the_placeholder_account_stays_in_the_test_fixtures() -> None:
    """No account id belongs in the repository. The placeholder is allowed in
    the policy test and in unit tests, so that a real-looking registry is
    not copied into a manifest, a document or Terraform."""
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    allowed = (
        POLICY_TEST.relative_to(REPO_ROOT).as_posix() + "/",
        "tests/unit/",
    )
    found = []
    for name in tracked:
        path = REPO_ROOT / name
        if name.startswith(allowed) or not path.is_file():
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        if PLACEHOLDER_ACCOUNT in text:
            found.append(name)
    assert not found, f"placeholder account id outside the policy test: {found}"
