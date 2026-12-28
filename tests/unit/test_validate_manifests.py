"""scripts/validate-manifests.sh must retry a failed schema download, and
must not hide a manifest that is invalid.

kubeconform fetches its schemas from raw.githubusercontent.com. On 2026-12-28
three pull requests went red on "failed downloading schema" with nothing
wrong in them. The script retries that case and no other. The behaviour tests
run it against a stub ``kubeconform`` on PATH; the rest hold the script, the
CI job and the pre-commit hook together.
"""

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "validate-manifests.sh"
WORKFLOW = REPO_ROOT / ".github/workflows/ci-cd.yaml"
PRE_COMMIT = REPO_ROOT / ".pre-commit-config.yaml"
CLUSTER_VERSION_FILES = [
    REPO_ROOT / "infrastructure/terraform/environments/aws/dev/variables.tf",
    REPO_ROOT / "infrastructure/terraform/modules/eks/variables.tf",
]

DOWNLOAD_ERROR = (
    "a.yaml - ConfigMap x failed validation: failed downloading schema at "
    "https://raw.githubusercontent.com/x.json: giving up after 3 attempt(s)"
)
# What kubeconform 0.8.0 prints for an HTTP status it does not retry itself.
DOWNLOAD_STATUS_ERROR = (
    "a.yaml - ConfigMap x failed validation: error while downloading schema at "
    "https://raw.githubusercontent.com/x.json - received HTTP status 403"
)
INVALID = "a.yaml - ConfigMap x is invalid: additional properties 'bogus' not allowed"

STUB_KUBECONFORM = """#!/bin/bash
# Stands in for kubeconform: fails STUB_FAILURES times with STUB_ERROR lines,
# then passes. Counts its runs and records its arguments.
n=$(($(cat "$STUB_COUNT_FILE" 2>/dev/null || echo 0) + 1))
echo "$n" > "$STUB_COUNT_FILE"
printf '%s\\n' "$@" > "$STUB_ARGS_FILE"
if [ "$n" -le "${STUB_FAILURES:-0}" ]; then
  printf '%s\\n' "$STUB_ERROR"
  echo "Summary: 1 resource found in 1 file - Valid: 0, Invalid: 0, Errors: 1, Skipped: 0"
  exit 1
fi
echo "Summary: 1 resource found in 1 file - Valid: 1, Invalid: 0, Errors: 0, Skipped: 0"
"""


@pytest.fixture
def run(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "kubeconform"
    stub.write_text(STUB_KUBECONFORM)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    count = tmp_path / "count"
    args = tmp_path / "args"

    def _run(*files: str, **env: str) -> tuple[subprocess.CompletedProcess[str], int, list[str]]:
        result = subprocess.run(
            ["bash", str(SCRIPT), *files],
            capture_output=True,
            text=True,
            check=False,
            env={
                "PATH": f"{bindir}:{os.environ['PATH']}",
                "HOME": str(tmp_path),
                "KUBECONFORM_CACHE": str(tmp_path / "cache"),
                "KUBECONFORM_RETRY_WAIT": "0",
                "STUB_COUNT_FILE": str(count),
                "STUB_ARGS_FILE": str(args),
                **env,
            },
        )
        return result, int(count.read_text()), args.read_text().splitlines()

    return _run


def test_passes_first_time_without_a_retry(run):
    result, runs, _ = run("a.yaml")
    assert result.returncode == 0
    assert runs == 1
    assert "Valid: 1" in result.stdout


def test_a_failed_download_is_retried_until_it_passes(run):
    result, runs, _ = run("a.yaml", STUB_FAILURES="2", STUB_ERROR=DOWNLOAD_ERROR)
    assert result.returncode == 0
    assert runs == 3
    assert "retrying" in result.stderr
    # Only the run that counted is printed.
    assert "failed downloading schema" not in result.stdout


def test_a_refused_download_is_retried_too(run):
    result, runs, _ = run("a.yaml", STUB_FAILURES="1", STUB_ERROR=DOWNLOAD_STATUS_ERROR)
    assert result.returncode == 0
    assert runs == 2


def test_downloads_that_keep_failing_fail_the_check(run):
    result, runs, _ = run(
        "a.yaml", STUB_FAILURES="99", STUB_ERROR=DOWNLOAD_ERROR, KUBECONFORM_ATTEMPTS="3"
    )
    assert result.returncode == 1
    assert runs == 3
    assert "failed downloading schema" in result.stdout
    # Says where the cache is, in case a damaged file there is the cause.
    assert "Schema cache:" in result.stderr


def test_an_invalid_manifest_is_not_retried(run):
    result, runs, _ = run("a.yaml", STUB_FAILURES="99", STUB_ERROR=INVALID)
    assert result.returncode == 1
    assert runs == 1
    assert "is invalid" in result.stdout


def test_an_invalid_manifest_beside_a_failed_download_is_not_retried(run):
    result, runs, _ = run("a.yaml", STUB_FAILURES="99", STUB_ERROR=f"{DOWNLOAD_ERROR}\n{INVALID}")
    assert result.returncode == 1
    assert runs == 1


def test_schemas_are_cached_and_files_go_to_one_process(run, tmp_path):
    _, runs, args = run("a.yaml", "b.yaml")
    assert runs == 1
    assert args[-2:] == ["a.yaml", "b.yaml"]
    assert args[args.index("-cache") + 1] == str(tmp_path / "cache")
    assert (tmp_path / "cache").is_dir()


def test_without_arguments_it_checks_what_argocd_syncs(run):
    _, _, args = run()
    files = [a for a in args if a.endswith((".yaml", ".yml"))]
    assert "infrastructure/kubernetes/monitoring.yaml" in files
    assert "infrastructure/argocd/platform-baseline.yaml" in files
    assert not [f for f in files if Path(f).name.startswith("kustomization.")]
    assert all(
        f.startswith(("infrastructure/kubernetes/", "infrastructure/argocd/")) for f in files
    )


def test_kubernetes_version_follows_the_cluster_version():
    match = re.search(r'(?m)^KUBERNETES_VERSION="(\d+\.\d+)\.\d+"$', SCRIPT.read_text())
    assert match, f"no KUBERNETES_VERSION in {SCRIPT.name}"
    for path in CLUSTER_VERSION_FILES:
        block = re.search(r'variable "cluster_version" \{.*?\n\}', path.read_text(), re.S)
        assert block, f"no cluster_version in {path}"
        default = re.search(r'default\s*=\s*"([^"]+)"', block.group(0))
        assert default, f"cluster_version has no default in {path}"
        assert default.group(1) == match.group(1), path


def test_ci_and_pre_commit_both_call_the_script():
    """One copy of the flags: neither caller may go back to its own kubeconform line."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["validate-kubernetes"]["steps"]
    assert any(s.get("run", "").strip() == "./scripts/validate-manifests.sh" for s in steps)
    assert "schema-location" not in WORKFLOW.read_text()

    hooks = [h for repo in yaml.safe_load(PRE_COMMIT.read_text())["repos"] for h in repo["hooks"]]
    hook = next(h for h in hooks if h["id"] == "kubeconform")
    assert hook["entry"] == "scripts/validate-manifests.sh"
    assert "args" not in hook
    # Parallel batches would write the same cache files.
    assert hook["require_serial"] is True


def test_ci_keeps_the_schema_cache_in_both_jobs_that_run_kubeconform():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    cache_default = re.search(
        r'CACHE_DIR="\$\{KUBECONFORM_CACHE:-\$\{XDG_CACHE_HOME:-\$HOME/\.cache\}/kubeconform\}"',
        SCRIPT.read_text(),
    )
    assert cache_default, (
        "the script's default cache directory changed: update the workflow cache path"
    )
    for job in ("validate-kubernetes", "pre-commit"):
        paths = [s.get("with", {}).get("path") for s in workflow["jobs"][job]["steps"]]
        assert "~/.cache/kubeconform" in paths, job
