"""The teardown script must not stop without a message.

On 2026-12-31 a rerun of ``scripts/destroy-aws.sh`` after a destroy that had
stopped part-way ended after its banner with exit 1 and no message
(``docs/evidence/session-2026-12-31/teardown.txt``). The likely cause: the
state had no outputs left, and the lookup of the cluster's region failed
under ``set -e`` and ``pipefail``. Terraform 1.17.3 on an empty local state
stops the old lookup lines that way; that was read and not saved.

These tests run the script against stubs of ``terraform``, ``aws``,
``kubectl`` and ``gh``. The stub ``terraform`` refuses ``state list``, so
every run ends in the preflight, before anything would be changed: they show
that the script gets that far and says why it stops, not that a rerun then
destroys what is left. The stubs record every call so the tests can show
that nothing else was asked for.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "destroy-aws.sh"

# `terraform output` as Terraform 1.17 behaves: with no outputs in the state
# it warns on stderr, prints nothing and exits 0. With STUB_OUTPUTS=1 the
# state still has them.
STUB_TERRAFORM = """#!/bin/bash
echo "terraform $*" >> "${STUB_LOG}"
case "$1" in
  output)
    if [[ "${STUB_OUTPUTS:-}" == "1" ]]; then
      case "$*" in
        *cluster_name*) printf 'stub-cluster' ;;
        *configure_kubectl*) printf 'aws eks --region eu-north-1 update-kubeconfig --name stub-cluster' ;;
      esac
    else
      echo "Warning: No outputs found" >&2
    fi
    exit 0 ;;
  state)
    echo "stub: no credentials" >&2
    exit 1 ;;
  *)
    echo "stub terraform: unexpected call: $*" >&2
    exit 97 ;;
esac
"""

STUB_OTHER = """#!/bin/bash
echo "$(basename "$0") $*" >> "${STUB_LOG}"
exit 1
"""


# The shebang is /bin/bash, which on macOS is 3.2; CI has a newer one.
SHELLS = sorted({"bash", *(["/bin/bash"] if Path("/bin/bash").exists() else [])})


@pytest.fixture(params=SHELLS)
def run(tmp_path, request):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (
        ("terraform", STUB_TERRAFORM),
        ("aws", STUB_OTHER),
        ("kubectl", STUB_OTHER),
        ("gh", STUB_OTHER),
    ):
        stub = bindir / name
        stub.write_text(body)
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.log"
    log.touch()

    def _run(*args: str, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        base = {k: v for k, v in os.environ.items() if k not in ("CLUSTER_NAME", "AWS_REGION")}
        result = subprocess.run(
            [request.param, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            timeout=60,
            env={
                **base,
                "PATH": f"{bindir}:{os.environ['PATH']}",
                "STUB_LOG": str(log),
                "KUBECONFIG": str(tmp_path / "caller-kubeconfig"),
                **env,
            },
        )
        return result, log.read_text().splitlines()

    return _run


def _changing(calls: list[str]) -> list[str]:
    read_only = (
        "terraform output",
        "terraform state list",
        "aws eks update-kubeconfig",
        "gh run list",
    )
    return [c for c in calls if not c.startswith(read_only)]


def test_a_state_without_outputs_falls_back_to_the_defaults(run):
    result, calls = run("--force")
    out = result.stdout + result.stderr
    assert "Cluster: mlops-platform-dev" in out
    assert "Region: eu-west-1" in out
    assert "not readable from the state's outputs" in out
    # It went on to the preflight, which is where the stub stops it.
    assert "terraform cannot read the state" in out
    assert result.returncode == 1
    assert _changing(calls) == []


def test_outputs_in_the_state_are_used(run):
    result, calls = run("--force", STUB_OUTPUTS="1")
    out = result.stdout + result.stderr
    assert "Cluster: stub-cluster" in out
    assert "Region: eu-north-1" in out
    assert "not readable from the state's outputs" not in out
    assert any(
        c.startswith("aws eks update-kubeconfig --region eu-north-1 --name stub-cluster")
        for c in calls
    )
    assert _changing(calls) == []


def test_a_failed_run_says_that_it_stopped(run):
    result, _ = run("--force")
    assert result.returncode == 1
    assert "destroy-aws.sh stopped with exit 1" in result.stdout.splitlines()[-1]


def test_the_callers_kubeconfig_is_left_alone(run, tmp_path):
    caller = tmp_path / "caller-kubeconfig"
    caller.write_text("caller\n")
    _, calls = run("--force")
    assert caller.read_text() == "caller\n"
    used = next(c for c in calls if c.startswith("aws eks update-kubeconfig")).split(
        "--kubeconfig "
    )[1]
    assert used != str(caller)
    assert not Path(used).exists()


def test_help_ends_quietly(run):
    result, calls = run("--help")
    assert result.returncode == 0
    assert "stopped with exit" not in result.stdout + result.stderr
    assert calls == []


def test_the_environment_comes_before_the_defaults(run):
    result, calls = run("--force", CLUSTER_NAME="env-cluster", AWS_REGION="eu-central-1")
    out = result.stdout + result.stderr
    assert "Cluster: env-cluster" in out
    assert "Region: eu-central-1" in out
    assert _changing(calls) == []


def test_outputs_in_the_state_come_before_the_environment(run):
    result, _ = run(
        "--force", STUB_OUTPUTS="1", CLUSTER_NAME="env-cluster", AWS_REGION="eu-central-1"
    )
    out = result.stdout + result.stderr
    assert "Cluster: stub-cluster" in out
    assert "Region: eu-north-1" in out


def test_every_exit_goes_through_the_handler():
    """One EXIT trap, and each deliberate `exit 0` marks the run as finished.

    The handler turns an exit status of 0 without that mark into a failure:
    bash 3.2 reports 0 to an EXIT trap after an unbound-variable abort.
    """
    lines = [line.strip() for line in SCRIPT.read_text().splitlines()]
    code = [line for line in lines if line and not line.startswith("#")]
    assert [line for line in code if line.startswith("trap ")] == ["trap on_exit EXIT"]
    for i, line in enumerate(code):
        if "exit 0" in line:
            assert "FINISHED=1" in line or code[i - 1] == "FINISHED=1", line
    main_body = code[code.index("main() {") :]
    assert main_body[: main_body.index("}")][-1] == "FINISHED=1"
