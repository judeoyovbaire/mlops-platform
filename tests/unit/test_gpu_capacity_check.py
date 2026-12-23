"""scripts/check-gpu-capacity.sh must ask about what the GPU pool can launch,
and must never report capacity it did not see.

The script reads the spot placement score before a session is dispatched. A
score for instance types the pool does not allow, or for fewer nodes than the
session needs, would say "go" about capacity the Karpenter pool cannot use.
The behaviour tests run the script against a stub ``aws`` on PATH.
"""

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check-gpu-capacity.sh"
KARPENTER = REPO_ROOT / "infrastructure/terraform/modules/aws-platform/karpenter.tf"
WORKFLOW = REPO_ROOT / ".github/workflows/ci-cd.yaml"
BOOTSTRAP = REPO_ROOT / "infrastructure/terraform/bootstrap/aws/main.tf"

STUB_AWS = """#!/bin/bash
# Stands in for the AWS CLI: the region score, or the per-zone rows.
[ -n "$STUB_ARGS_FILE" ] && printf '%s\\n' "$@" > "$STUB_ARGS_FILE"
[ -n "$STUB_FAIL" ] && { echo "An error occurred (UnauthorizedOperation)" >&2; exit 254; }
case " $* " in
  *" --single-availability-zone "*)
    [ -n "$STUB_ZONES_FAIL" ] && exit 254
    printf 'euw1-az2\\t%s\\neuw1-az1\\t%s\\n' "$STUB_SCORE" "$STUB_SCORE" ;;
  *) echo "$STUB_SCORE" ;;
esac
"""


def _default(name: str) -> str:
    match = re.search(rf"\$\{{{name}:-(?P<value>[^}}]+)\}}", SCRIPT.read_text())
    assert match, f"no default for {name} in {SCRIPT.name}"
    return match.group("value")


def _gpu_pool() -> str:
    """The Terraform resource that holds the gpu-workloads NodePool, whatever its position."""
    blocks = re.split(r"(?m)^resource \"", KARPENTER.read_text())
    pools = [block for block in blocks if "name: gpu-workloads" in block]
    assert len(pools) == 1, f"expected one resource with the gpu-workloads pool, found {len(pools)}"
    return pools[0]


def _requirement(pool: str, key: str) -> list[str]:
    match = re.search(
        rf"key: {re.escape(key)}\s+operator: In\s+values: \[(?P<values>[^\]]*)\]", pool
    )
    assert match, f"{key} not found in the gpu-workloads pool"
    return [v.strip().strip('"') for v in match.group("values").split(",")]


def _run(tmp_path: Path, *args: str, **stub: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    aws = bin_dir / "aws"
    aws.write_text(STUB_AWS)
    aws.chmod(aws.stat().st_mode | stat.S_IEXEC)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "STUB_SCORE": "1", **stub}
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, check=False
    )


def test_script_is_executable() -> None:
    assert os.access(SCRIPT, os.X_OK)


def _pool_types() -> set[str]:
    pool = _gpu_pool()
    families = _requirement(pool, "karpenter.k8s.aws/instance-family")
    sizes = _requirement(pool, "karpenter.k8s.aws/instance-size")
    return {f"{family}.{size}" for family in families for size in sizes}


def test_default_instance_types_are_exactly_what_the_pool_allows() -> None:
    asked = _default("GPU_INSTANCE_TYPES").split(",")
    assert len(asked) == len(set(asked)), f"a type is listed twice: {asked}"
    assert set(asked) == _pool_types(), (
        f"the pool allows {sorted(_pool_types())}; the script asks about {sorted(asked)}. "
        "A score for a different set says nothing about what Karpenter can launch."
    )


def test_two_of_the_largest_pool_type_fit_the_pool_limits_and_the_spot_quota() -> None:
    """Sizes are 4 vCPU and 16 GiB per 'xlarge' step; the spot quota is 32 vCPU."""
    pool = _gpu_pool()
    steps = {"xlarge": 1, "2xlarge": 2, "4xlarge": 4}
    sizes = _requirement(pool, "karpenter.k8s.aws/instance-size")
    assert set(sizes) <= set(steps), f"unknown size in {sizes}: add it here with its vCPUs"
    largest = max(steps[size] for size in sizes)
    gpus = int(re.search(r'nvidia\.com/gpu: "(\d+)"', pool).group(1))  # type: ignore[union-attr]
    cpu = int(re.search(r'(?m)^\s+cpu: "(\d+)"', pool).group(1))  # type: ignore[union-attr]
    memory = int(re.search(r"(?m)^\s+memory: (\d+)Gi", pool).group(1))  # type: ignore[union-attr]
    assert cpu == gpus * largest * 4, "cpu limit is not the node limit times the largest size"
    assert memory == gpus * largest * 16, (
        "memory limit is not the node limit times the largest size"
    )
    assert cpu <= 32, "more vCPUs than the G and VT spot quota (32)"


def test_default_count_is_the_pool_gpu_limit() -> None:
    match = re.search(r'nvidia\.com/gpu: "(?P<gpus>\d+)"', _gpu_pool())
    assert match, "gpu limit not found in the gpu-workloads pool"
    assert _default("GPU_NODE_COUNT") == match.group("gpus")


def test_pool_is_spot_only_so_the_spot_score_is_the_right_question() -> None:
    assert _requirement(_gpu_pool(), "karpenter.sh/capacity-type") == ["spot"]


def test_each_instance_type_is_passed_as_its_own_argument(tmp_path: Path) -> None:
    """One string holding three types is rejected by the API as an invalid type."""
    args_file = tmp_path / "args"
    result = _run(tmp_path, STUB_SCORE="9", STUB_ARGS_FILE=str(args_file))
    assert result.returncode == 0, result.stderr
    args = args_file.read_text().splitlines()
    start = args.index("--instance-types") + 1
    assert args[start : start + 3] == ["g5.xlarge", "g5.2xlarge", "g5.4xlarge"]
    assert args[start + 3].startswith("--")
    assert "2 of [g5.xlarge g5.2xlarge g5.4xlarge]" in result.stdout


def test_instance_types_can_be_narrowed(tmp_path: Path) -> None:
    args_file = tmp_path / "args"
    result = _run(
        tmp_path, "--instance-types", "g5.xlarge", STUB_SCORE="9", STUB_ARGS_FILE=str(args_file)
    )
    assert result.returncode == 0, result.stderr
    args = args_file.read_text().splitlines()
    start = args.index("--instance-types") + 1
    assert args[start] == "g5.xlarge"
    assert args[start + 1].startswith("--")


def test_each_call_attempt_is_bounded_by_timeouts(tmp_path: Path) -> None:
    args_file = tmp_path / "args"
    result = _run(tmp_path, STUB_SCORE="9", STUB_ARGS_FILE=str(args_file))
    assert result.returncode == 0, result.stderr
    args = args_file.read_text().splitlines()
    for flag in ("--cli-connect-timeout", "--cli-read-timeout"):
        seconds = int(args[args.index(flag) + 1])
        assert 1 <= seconds <= 60, f"{flag} is {seconds} s"


def test_the_old_single_type_variable_is_refused_not_ignored(tmp_path: Path) -> None:
    result = _run(tmp_path, STUB_SCORE="9", GPU_INSTANCE_TYPE="g5.xlarge")
    assert result.returncode == 2
    assert "GPU_INSTANCE_TYPES" in result.stderr


def test_low_score_is_exit_1(tmp_path: Path) -> None:
    result = _run(tmp_path, STUB_SCORE="1")
    assert result.returncode == 1
    assert "BELOW the threshold of 5" in result.stderr
    assert "euw1-az1\t1" in result.stdout


@pytest.mark.parametrize("score", ["5", "9", "10"])
def test_score_at_or_above_the_threshold_is_exit_0(tmp_path: Path, score: str) -> None:
    result = _run(tmp_path, STUB_SCORE=score)
    assert result.returncode == 0, result.stderr
    assert "At or above the threshold of 5" in result.stdout


@pytest.mark.parametrize("threshold", ["08", "09", "010"])
def test_a_threshold_with_a_leading_zero_does_not_pass_a_low_score(
    tmp_path: Path, threshold: str
) -> None:
    result = _run(tmp_path, "--min-score", threshold, STUB_SCORE="1")
    assert result.returncode == 1, result.stdout + result.stderr


def test_threshold_from_the_environment_is_read_in_base_10(tmp_path: Path) -> None:
    assert _run(tmp_path, STUB_SCORE="7", GPU_MIN_SCORE="08").returncode == 1
    assert _run(tmp_path, STUB_SCORE="8", GPU_MIN_SCORE="08").returncode == 0


@pytest.mark.parametrize(
    "args",
    [
        ("--count",),
        ("--min-score",),
        ("--count", "two"),
        ("--min-score", "-1"),
        ("--nonsense",),
        ("--min-score", "0"),
        ("--min-score", "11"),
        ("--min-score", "18446744073709551617"),
        ("--count", "0"),
        ("--instance-types",),
        ("--instance-types", ""),
        ("--instance-types", "g5.xlarge g5.2xlarge"),
        ("--instance-types", "g5.xlarge,,g5.2xlarge"),
        ("--instance-types", "g5.xlarge,"),
        ("--instance-types", ",g5.xlarge"),
        ("--instance-types", "-g5.xlarge"),
        ("--instance-types", "g5.xlarge\ng4dn.xlarge"),
        ("--instance-types", "g5.xlarge,g5.xlarge"),
        ("--instance-types", "--count"),
        ("--instance-type", "g5.xlarge"),
    ],
)
def test_usage_errors_are_exit_2_not_a_capacity_answer(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    result = _run(tmp_path, *args, STUB_SCORE="9")
    assert result.returncode == 2, result.stdout + result.stderr


def test_an_api_failure_is_exit_2(tmp_path: Path) -> None:
    result = _run(tmp_path, STUB_FAIL="1")
    assert result.returncode == 2
    assert "could not read" in result.stderr


def test_no_score_for_the_type_is_exit_2(tmp_path: Path) -> None:
    result = _run(tmp_path, STUB_SCORE="None")
    assert result.returncode == 2
    assert "no spot placement score" in result.stderr


def test_missing_zone_scores_are_said_and_do_not_change_the_answer(tmp_path: Path) -> None:
    result = _run(tmp_path, STUB_SCORE="9", STUB_ZONES_FAIL="1")
    assert result.returncode == 0
    assert "per-zone scores not available" in result.stdout


def test_workflow_gate_is_in_the_deploy_job_before_terraform() -> None:
    workflow = WORKFLOW.read_text()
    assert re.search(r"(?m)^      gpu_capacity_check:\n(?:.*\n){2}        default: false", workflow)
    job = re.search(
        r"(?ms)^  deploy-infra-aws:\n(?P<body>.*?)(?=^  [a-z][a-z0-9-]*:\n|\Z)", workflow
    )
    assert job, "deploy-infra-aws job not found"
    body = job.group("body")
    gate = body.index("run: ./scripts/check-gpu-capacity.sh")
    assert "if: github.event.inputs.gpu_capacity_check == 'true'" in body[:gate]
    assert (
        body.index("name: Configure AWS credentials (OIDC)")
        < gate
        < body.index("name: Terraform Init")
    )
    assert workflow.count("./scripts/check-gpu-capacity.sh") == 1


def test_deploy_role_may_read_the_score() -> None:
    assert '"ec2:GetSpotPlacementScores"' in BOOTSTRAP.read_text()
