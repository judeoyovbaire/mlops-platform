"""The deploy role: who may assume it, and what it may do in ECR.

The role is defined in the bootstrap stack, which is applied by hand. These
tests hold the trust policy's subjects and the statements for the session
copy of the vLLM image (ADR-023) to what the workflows and the Terraform
module use. They do not show that a deploy with the repository on works.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
TERRAFORM = REPO_ROOT / "infrastructure/terraform"
BOOTSTRAP = (TERRAFORM / "bootstrap/aws/main.tf").read_text()
WORKFLOWS = REPO_ROOT / ".github/workflows"


def _statement(sid: str) -> str:
    """One policy statement, with runs of whitespace collapsed (terraform fmt aligns)."""
    pattern = r'\{\s*Sid\s*=\s*"' + re.escape(sid) + r'".*?\n      \}'
    match = re.search(pattern, BOOTSTRAP, re.S)
    assert match, sid
    return " ".join(match.group(0).split())


PREFIX = "repo:${var.github_org}/${var.github_repo}:"


def _trust_condition() -> str:
    """The Condition block of the role's trust policy."""
    start = BOOTSTRAP.index('Action = "sts:AssumeRoleWithWebIdentity"')
    start = BOOTSTRAP.index("Condition = {", start)
    return BOOTSTRAP[start : BOOTSTRAP.index("\n    ]\n", start)]


def _subjects() -> list[str]:
    """Every subject in the trust policy, whatever it looks like."""
    block = re.search(
        r'"token\.actions\.githubusercontent\.com:sub" = \[(.*?)\]', _trust_condition(), re.S
    )
    assert block, "trust policy subjects not found"
    lines = [line.strip() for line in block.group(1).splitlines() if line.strip()]
    subjects = []
    for line in lines:
        match = re.fullmatch(r'"([^"]+)",?', line)
        assert match, f"not a plain string in the subject list: {line}"
        subjects.append(match.group(1))
    return subjects


def test_the_audience_and_the_subjects_are_exact_matches_in_one_block() -> None:
    """Two blocks with the same operator name in one HCL object: the second
    replaces the first, silently. That would drop the audience check."""
    condition = _trust_condition()
    operators = re.findall(r"^\s*(String\w+|ForAny\w*:\w+|ForAll\w*:\w+)\s*=\s*\{", condition, re.M)
    assert operators == ["StringEquals"], operators
    assert '"token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"' in condition
    assert condition.index(":aud") < condition.index(":sub")


def test_the_role_trusts_main_pull_requests_and_the_dev_environment() -> None:
    assert _subjects() == [
        PREFIX + "ref:refs/heads/main",
        PREFIX + "pull_request",
        PREFIX + "environment:dev",
    ]


def test_no_subject_is_a_wildcard() -> None:
    """GitHub creates an environment the first time a job names a new one, so
    "environment:*" let a branch's copy of a workflow pick its own."""
    for subject in _subjects():
        assert subject.startswith(PREFIX), subject
        assert "*" not in subject and "?" not in subject, subject


def test_every_environment_a_workflow_can_name_is_trusted() -> None:
    trusted = {
        s.removeprefix(PREFIX + "environment:")
        for s in _subjects()
        if s.startswith(PREFIX + "environment:")
    }
    named = set()
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        workflow = yaml.safe_load(path.read_text())
        triggers = workflow.get("on", workflow.get(True)) or {}
        dispatch = triggers.get("workflow_dispatch") if isinstance(triggers, dict) else None
        options = ((dispatch or {}).get("inputs") or {}).get("environment", {}).get("options", [])
        for job in workflow["jobs"].values():
            environment = job.get("environment")
            if not environment:
                continue
            if "github.event.inputs.environment" in str(environment):
                assert options, f"{path.name}: an environment input with no fixed options"
                named |= set(options)
            else:
                named.add(environment if isinstance(environment, str) else environment["name"])
    assert named, "no workflow job names an environment"
    # Equal, not a subset: an environment that no workflow uses is trusted
    # only as long as a repository setting keeps it from being recreated.
    assert named == trusted, named ^ trusted


def test_the_role_may_manage_and_fill_one_repository_path_per_cluster() -> None:
    statement = _statement("ECRSessionRepository")
    resource = re.search(r'Resource = "([^"]+)"', statement)
    assert resource
    assert resource.group(1).endswith(":repository/${var.project_name}-*/vllm/vllm-openai")
    # It is the path Terraform gives the repository.
    storage = (TERRAFORM / "modules/eks/storage.tf").read_text()
    assert 'name = "${var.cluster_name}/vllm/vllm-openai"' in " ".join(storage.split())
    actions = set(re.findall(r'"(ecr:[A-Za-z*]+)"', statement))
    assert actions == {
        "ecr:CreateRepository",
        "ecr:DeleteRepository",
        "ecr:DescribeRepositories",
        "ecr:TagResource",
        "ecr:UntagResource",
        "ecr:ListTagsForResource",
        "ecr:BatchCheckLayerAvailability",
        "ecr:InitiateLayerUpload",
        "ecr:UploadLayerPart",
        "ecr:CompleteLayerUpload",
        "ecr:PutImage",
        "ecr:BatchGetImage",
        "ecr:DescribeImages",
    }


def test_the_only_ecr_action_on_every_resource_is_the_login() -> None:
    login = _statement("ECRLogin")
    assert 'Action = "ecr:GetAuthorizationToken"' in login and 'Resource = "*"' in login
    assert "ecr:*" not in BOOTSTRAP
    # Every private-registry action is in one of the two statements.
    everywhere = set(re.findall(r'"(ecr:[A-Za-z*?]+)"', BOOTSTRAP))
    in_statements = set(
        re.findall(r'"(ecr:[A-Za-z*?]+)"', _statement("ECRSessionRepository") + login)
    )
    assert not any("*" in action or "?" in action for action in everywhere), everywhere
    assert everywhere == in_statements


def test_the_access_matrix_lists_the_repository_and_the_login() -> None:
    matrix = (REPO_ROOT / "docs/irsa-access-matrix.md").read_text()
    row = next(line for line in matrix.splitlines() if "mlops-platform-github-actions" in line)
    assert "vllm/vllm-openai" in row and "ecr:GetAuthorizationToken" in row
