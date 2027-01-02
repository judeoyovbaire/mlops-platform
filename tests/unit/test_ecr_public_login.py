"""The deploy job pulls the Karpenter chart logged in, not anonymously.

`public.ecr.aws` limits anonymous pulls by source address, and a shared
runner reached that limit on the first deploy of 2026-12-22 and of
2026-12-31. These tests hold the login step in place, before Terraform, and
the two actions it needs on the deploy role. They do not show that the Helm
provider uses the login: that takes a deploy.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github/workflows/ci-cd.yaml"
BOOTSTRAP = REPO_ROOT / "infrastructure/terraform/bootstrap/aws/main.tf"
KARPENTER = REPO_ROOT / "infrastructure/terraform/modules/aws-platform/karpenter.tf"
MATRIX = REPO_ROOT / "docs/irsa-access-matrix.md"
TERRAFORM = REPO_ROOT / "infrastructure/terraform"


def _deploy_steps() -> list[dict]:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    return workflow["jobs"]["deploy-infra-aws"]["steps"]


def test_the_deploy_job_logs_in_before_terraform() -> None:
    names = [step.get("name", "") for step in _deploy_steps()]
    login = names.index("Log in to public ECR (Karpenter chart)")
    assert names.index("Configure AWS credentials (OIDC)") < login < names.index("Terraform Init")
    step = _deploy_steps()[login]
    assert "if" not in step, "the login is not optional"
    assert "continue-on-error" not in step
    run = step["run"]
    # ECR Public issues tokens in us-east-1 only, whatever region the stack is in.
    assert "aws ecr-public get-login-password --region us-east-1" in run
    # `run` steps get `bash -e` with no pipefail unless a shell is named.
    assert run.index("set -o pipefail") < run.index("aws ecr-public")
    assert "helm registry login --username AWS --password-stdin public.ecr.aws" in run
    assert "exit 1" in run


def test_the_token_is_not_passed_where_it_could_be_printed_or_stored() -> None:
    run = next(s for s in _deploy_steps() if s.get("name", "").startswith("Log in to public ECR"))[
        "run"
    ]
    assert "--password " not in run and "--password=" not in run
    # Not through Terraform either: a repository_password would land in state,
    # which the deploy job uploads as an artifact.
    for path in TERRAFORM.rglob("*.tf"):
        if ".terraform" in path.parts:
            continue
        text = path.read_text()
        assert "repository_password" not in text, path
        assert "aws_ecrpublic_authorization_token" not in text, path


def test_the_registry_logged_in_to_is_the_one_the_chart_comes_from() -> None:
    assert 'repository = "oci://public.ecr.aws/karpenter"' in KARPENTER.read_text()


def test_deploy_role_may_get_the_token_and_nothing_wider() -> None:
    text = BOOTSTRAP.read_text()
    assert '"ecr-public:GetAuthorizationToken"' in text
    assert '"sts:GetServiceBearerToken"' in text
    assert "ecr-public:*" not in text
    assert len(re.findall(r'"ecr-public:[A-Za-z*]+"', text)) == 1
    assert '"sts:*"' not in text


def test_checkov_baseline_covers_the_token_action() -> None:
    """Checkov reports the token action as credentials exposure; CI fails without this."""
    baseline = json.loads((TERRAFORM / ".checkov.baseline").read_text())
    ids = [
        finding["check_ids"]
        for entry in baseline["failed_checks"]
        for finding in entry["findings"]
        if finding["resource"] == "aws_iam_policy.terraform_services"
    ]
    assert ids and "CKV_AWS_287" in ids[0]


def test_the_plan_job_logs_in_when_it_can_and_never_fails_on_it() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["terraform-plan-aws"]["steps"]
    names = [step.get("name", "") for step in steps]
    login = names.index("Log in to public ECR (Karpenter chart)")
    assert login < names.index("Terraform Init")
    run = steps[login]["run"]
    assert "helm registry login --username AWS --password-stdin public.ecr.aws" in run
    assert "exit 1" not in run and "::warning::" in run
    assert run.index("set -o pipefail") < run.index("aws ecr-public")
    assert steps[login]["if"] == "steps.aws-creds.outcome == 'success'"


def test_the_runbook_says_the_stack_must_be_applied_before_any_deploy() -> None:
    runbook = (REPO_ROOT / "docs/runbooks/burst-session.md").read_text()
    before = runbook[runbook.index("## Before the session") : runbook.index("## Deploy")]
    assert "**Bootstrap stack applied (every session).**" in before
    assert "ecr-public:GetAuthorizationToken" in before


def test_the_access_matrix_lists_the_permission() -> None:
    row = next(
        line for line in MATRIX.read_text().splitlines() if "mlops-platform-github-actions" in line
    )
    assert "ecr-public:GetAuthorizationToken" in row
    assert "sts:GetServiceBearerToken" in row
