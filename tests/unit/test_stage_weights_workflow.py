"""The staging workflow against the pins, the script and the deploy role.

`.github/workflows/stage-weights.yaml` stages model weights from a runner
(ADR-022). These tests hold what can be held without running it: each matrix
row is a pin an InferenceService carries, the job that needs no credentials
has none, the upload refuses an unpinned manifest, and the deploy role's new
statements are the narrow ones. They do not show that the workflow works.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/stage-weights.yaml"
WORKFLOW = yaml.safe_load(WORKFLOW_PATH.read_text())
# PyYAML reads the key `on` as True.
TRIGGERS = WORKFLOW.get("on", WORKFLOW.get(True))
JOBS = WORKFLOW["jobs"]
STAGED = REPO_ROOT / "examples/llm-inference/kserve-vllm-s3.yaml"
BASE = REPO_ROOT / "examples/llm-inference/kserve-vllm.yaml"
BOOTSTRAP = (REPO_ROOT / "infrastructure/terraform/bootstrap/aws/main.tf").read_text()
STORAGE = (REPO_ROOT / "infrastructure/terraform/modules/eks/storage.tf").read_text()
LOCK = REPO_ROOT / "scripts/weights/requirements-stage.txt"


def _pins() -> list[dict[str, str]]:
    """name, repo, revision and digest of every staged InferenceService."""
    revisions = {}
    for doc in yaml.safe_load_all(BASE.read_text()):
        if doc and doc.get("kind") == "InferenceService":
            args = doc["spec"]["predictor"]["containers"][0]["args"]
            flags = dict(arg.removeprefix("--").split("=", 1) for arg in args if "=" in arg)
            revisions[flags["revision"]] = flags["model"]
    pins = []
    for doc in yaml.safe_load_all(STAGED.read_text()):
        if not doc or doc.get("kind") != "InferenceService":
            continue
        (init,) = doc["spec"]["predictor"]["initContainers"]
        flags = dict(arg.removeprefix("--").split("=", 1) for arg in init["args"])
        _, name, revision = flags["prefix"].split("/")
        pins.append(
            {
                "name": name,
                "repo": revisions[revision],
                "revision": revision,
                "manifest_sha256": flags["manifest-sha256"],
            }
        )
    return sorted(pins, key=lambda pin: pin["name"])


def _matrix(job: str) -> list[dict[str, str]]:
    return sorted(JOBS[job]["strategy"]["matrix"]["include"], key=lambda row: row["name"])


def _step(job: str, name: str) -> dict:
    (step,) = [s for s in JOBS[job]["steps"] if s.get("name") == name]
    return step


def test_each_matrix_row_is_a_pin_an_inference_service_carries() -> None:
    assert _pins(), "no staged InferenceService found"
    assert _matrix("verify-pins") == _pins()
    assert _matrix("stage") == _pins()


def test_checking_a_pin_needs_no_credentials() -> None:
    assert WORKFLOW["permissions"] == {"contents": "read"}
    job = JOBS["verify-pins"]
    assert "permissions" not in job and "environment" not in job
    assert not any("aws-actions" in step.get("uses", "") for step in job["steps"])
    run = _step("verify-pins", "Recompute the manifest digest from the Hub")["run"]
    assert "--manifest-only" in run
    assert '--expect-manifest-sha256 "${{ matrix.manifest_sha256 }}"' in run
    assert "--bucket" not in run


def test_staging_waits_for_the_pins_and_refuses_an_unpinned_manifest() -> None:
    job = JOBS["stage"]
    assert job["needs"] == "verify-pins"
    assert job["if"] == "github.event.inputs.action == 'stage'"
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    assert job["strategy"]["fail-fast"] is False
    run = _step("stage", "Stage the revision")["run"]
    args = shlex.split(run.replace("\\\n", " "))
    for flag in ("--stream", "--resume", "--expect-manifest-sha256", "--bucket", "--workdir"):
        assert flag in args, flag
    assert "--dry-run" not in args and "--manifest-only" not in args


def test_the_default_action_uploads_nothing() -> None:
    action = TRIGGERS["workflow_dispatch"]["inputs"]["action"]
    assert action["default"] == "verify-pins"
    assert action["options"] == ["verify-pins", "stage"]
    assert list(TRIGGERS) == ["workflow_dispatch"], "dispatched by hand only"


def test_it_does_not_share_the_deploy_workflows_concurrency_group() -> None:
    group = WORKFLOW["concurrency"]["group"]
    assert group.startswith("stage-weights-")
    # A pin check does not queue behind, or displace, a staging run.
    assert "github.event.inputs.action" in group
    assert "github.workflow" not in group and "github.ref" not in group
    assert WORKFLOW["concurrency"]["cancel-in-progress"] is False


def test_the_bucket_name_is_the_one_terraform_gives_it() -> None:
    assert (
        'bucket = "${var.cluster_name}-model-weights-${data.aws_caller_identity.current.account_id}"'
        in STORAGE
    )
    run = _step("stage", "Find the weights bucket")["run"]
    assert (
        'bucket="mlops-platform-${{ github.event.inputs.environment }}-model-weights-${account_id}"'
        in run
    )
    assert "aws s3api head-bucket" in run and "exit 1" in run
    # The account id is part of the name: keep it out of the log.
    assert run.index("::add-mask::") < run.index("bucket=")


def test_disk_use_is_captured_and_xet_is_off_as_a_precaution() -> None:
    assert WORKFLOW["env"]["HF_HUB_DISABLE_XET"] == "1"
    names = [step.get("name", "") for step in JOBS["stage"]["steps"]]
    assert names.index("Disk before") < names.index("Stage the revision")
    after = _step("stage", "Disk after, and what was left in the work directory")
    assert after["if"] == "always()" and "df -h" in after["run"]


def test_actions_are_pinned_by_commit_and_dependencies_by_hash() -> None:
    for job in JOBS.values():
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
        install = [s for s in job["steps"] if s.get("name", "").startswith("Install the staging")]
        assert len(install) == 1
        assert "--require-hashes" in install[0]["run"]
        assert "scripts/weights/requirements-stage.txt" in install[0]["run"]
    text = LOCK.read_text()
    names = set(re.findall(r"(?m)^([a-z0-9][a-z0-9._-]*)==", text))
    assert {"boto3", "huggingface-hub"} <= names
    assert text.count("--hash=sha256:") >= len(names)


def test_the_stage_lock_does_not_rebuild_the_weights_fetch_image() -> None:
    build = yaml.safe_load((REPO_ROOT / ".github/workflows/build-sign-publish.yaml").read_text())
    paths = build.get("on", build.get(True))["push"]["paths"]
    assert "!scripts/weights/requirements-stage.*" in paths
    assert "!scripts/weights/stage_weights.py" in paths


def _statement(sid: str) -> str:
    """One policy statement, with runs of whitespace collapsed (terraform fmt aligns)."""
    pattern = r'\{\s*Sid\s*=\s*"' + re.escape(sid) + r'".*?\n      \}'
    match = re.search(pattern, BOOTSTRAP, re.S)
    assert match, sid
    return " ".join(match.group(0).split())


def test_deploy_role_may_use_the_key_only_through_s3_and_only_for_a_weights_bucket() -> None:
    statement = _statement("StageModelWeightsKey")
    assert 'Action = ["kms:GenerateDataKey", "kms:Decrypt"]' in statement
    assert '"aws:ResourceTag/Project" = var.project_name' in statement
    assert '"kms:ViaService" = "s3.${var.aws_region}.amazonaws.com"' in statement
    pattern = re.search(r'"kms:EncryptionContext:aws:s3:arn" = "([^"]+)"', statement)
    assert pattern, "no encryption-context condition"
    assert "kms:*" not in statement
    # The pattern is the ARN of the bucket Terraform creates, for any
    # environment and account, and of no other project bucket.
    as_regex = re.escape(pattern.group(1).replace("${var.project_name}", "mlops-platform"))
    as_regex = as_regex.replace(r"\*", ".*")
    assert re.fullmatch(as_regex, "arn:aws:s3:::mlops-platform-dev-model-weights-123456789012")
    for other in ("loki", "tempo", "tfstate"):
        assert not re.fullmatch(as_regex, f"arn:aws:s3:::mlops-platform-dev-{other}-123456789012")


def test_deploy_role_may_abort_an_upload_only_under_models_in_a_weights_bucket() -> None:
    statement = _statement("AbortWeightsUpload")
    assert 'Action = "s3:AbortMultipartUpload"' in statement
    assert 'Resource = "arn:aws:s3:::${var.project_name}-*-model-weights-*/models/*"' in statement
    assert BOOTSTRAP.count("s3:AbortMultipartUpload") == 1


def test_the_stage_job_runs_in_the_environment_with_a_deadline_and_installs_first() -> None:
    job = JOBS["stage"]
    assert job["environment"] == "${{ github.event.inputs.environment }}"
    assert 0 < job["timeout-minutes"] <= 60
    assert 0 < JOBS["verify-pins"]["timeout-minutes"] <= 15
    names = [step.get("name", "") for step in job["steps"]]
    # No package's install code runs with the role's credentials.
    assert names.index("Install the staging dependencies (hashed lock)") < names.index(
        "Configure AWS credentials (OIDC)"
    )
    creds = _step("stage", "Configure AWS credentials (OIDC)")
    assert creds["with"]["mask-aws-account-id"] is True
    assert "bucket" not in _step("stage", "Summary")["run"].replace("steps.bucket.outputs.name", "")


def test_the_bucket_prefix_is_the_cluster_name_terraform_uses() -> None:
    variables = (
        REPO_ROOT / "infrastructure/terraform/environments/aws/dev/variables.tf"
    ).read_text()
    block = variables[variables.index('variable "cluster_name"') :]
    assert re.search(r'default\s*=\s*"mlops-platform-dev"', block[: block.index("\n}\n")])
    assert TRIGGERS["workflow_dispatch"]["inputs"]["environment"]["options"] == ["dev"]


def test_the_access_matrix_lists_the_statements() -> None:
    matrix = (REPO_ROOT / "docs/irsa-access-matrix.md").read_text()
    row = next(line for line in matrix.splitlines() if "mlops-platform-github-actions" in line)
    for action in ("kms:GenerateDataKey", "kms:Decrypt", "s3:AbortMultipartUpload"):
        assert action in row, action
