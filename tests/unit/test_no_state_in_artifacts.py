"""Terraform state must not leave the account through a workflow artifact.

The repository is public, so any signed-in GitHub user can download a
workflow artifact. Until 2027-01-02 the deploy job uploaded a copy of the
state before each apply. The state bucket is versioned; that is the backup.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((REPO_ROOT / ".github/workflows").glob("*.y*ml"))
BOOTSTRAP = REPO_ROOT / "infrastructure/terraform/bootstrap/aws/main.tf"
# What may be uploaded: reports and build outputs, nothing read from state.
UPLOADS = {
    "ci-cd.yaml": {"bandit-security-report", "container-sboms", "coverage-report"},
    "infracost.yaml": {"infracost-diff-${{ matrix.cloud.name }}"},
}


def _steps():
    for path in WORKFLOWS:
        workflow = yaml.safe_load(path.read_text())
        for job_name, job in workflow["jobs"].items():
            for step in job.get("steps", []):
                yield path.name, job_name, step


def test_the_uploads_are_the_ones_listed_and_none_is_state() -> None:
    found: dict[str, set[str]] = {}
    for workflow, _job, step in _steps():
        if "upload-artifact" in step.get("uses", ""):
            found.setdefault(workflow, set()).add(step["with"]["name"])
            paths = str(step["with"].get("path", ""))
            assert not re.search(r"tfstate|tfplan|\.tfvars|kubeconfig", paths), (workflow, paths)
    assert found == UPLOADS


def test_no_step_writes_the_state_to_a_file() -> None:
    for workflow, job, step in _steps():
        run = step.get("run", "")
        assert "terraform state pull" not in run, (workflow, job)
        assert "terraform show -json" not in run, (workflow, job)


def test_the_state_bucket_keeps_versions() -> None:
    text = BOOTSTRAP.read_text()
    block = text[text.index('resource "aws_s3_bucket_versioning" "terraform_state"') :]
    assert re.search(r'status\s*=\s*"Enabled"', block[: block.index("\n}\n")])
