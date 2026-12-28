"""The release notes must list what changed since the previous tag, and only that.

The v2.0.0 release was first published with every pull request since the
start of the repository under one "Uncategorized" heading: the changelog
action sorted by labels the pull requests do not carry, and did not accept the
previous tag because its name is not a version. The notes now come from
scripts/release/release_notes.py, which the release workflow runs.
"""

import os
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "release" / "release_notes.py"
WORKFLOW = REPO_ROOT / ".github/workflows/release.yaml"

sys.path.insert(0, str(SCRIPT.parent))

import release_notes as notes  # noqa: E402


def test_subjects_are_sorted_by_conventional_commit_type() -> None:
    assert notes.classify("feat(karpenter): GPU pool takes three sizes (#271)") == "Features"
    assert notes.classify("fix: teardown preflight (#127)") == "Fixes"
    assert notes.classify("docs(evidence): session 6 (#272)") == "Documentation"
    assert notes.classify("refactor!: remove unexercised manifests (#107)") == "Other changes"
    assert notes.classify("ci: run tflint in CI (#236)") == "Other changes"


def test_dependency_updates_are_their_own_group_whatever_the_type() -> None:
    assert notes.classify("chore(deps): update helm release keda (#261)") == notes.DEPENDENCIES
    assert notes.classify("fix(deps): pretrained stops taking PyPI (#134)") == notes.DEPENDENCIES
    assert notes.classify("chore(renovate): hold dcgm-exporter (#207)") == notes.DEPENDENCIES


def test_a_subject_that_is_not_a_conventional_commit_is_still_listed() -> None:
    subject = "Update the readme"
    assert notes.classify(subject) == notes.UNSORTED
    assert f"- {subject}" in notes.render([subject], "v1.0.0", "v1.1.0", "o/r")


def test_dependency_updates_are_folded_and_come_after_the_rest() -> None:
    body = notes.render(
        ["chore(deps): update a (#2)", "feat: b (#1)", "chore(deps): update c (#3)"],
        "v1.0.0",
        "v1.1.0",
        "o/r",
    )
    assert "<summary>Dependency updates (2)</summary>" in body
    assert body.index("### Features") < body.index("<details>")
    assert body.index("- feat: b (#1)") < body.index("- chore(deps): update a (#2)")
    assert "### Fixes" not in body, "an empty section must not be printed"
    assert body.rstrip().endswith(
        "[v1.0.0...v1.1.0](https://github.com/o/r/compare/v1.0.0...v1.1.0)"
    )


def test_the_first_release_has_no_compare_link() -> None:
    assert "compare" not in notes.render(["feat: a"], None, "v1.0.0", "o/r")


def test_markup_and_mentions_in_a_subject_are_printed_as_text() -> None:
    body = notes.render(["fix: drop <details> for @someone (#9)"], None, "v1.0.0", "")
    assert "- fix: drop &lt;details&gt; for @&#8203;someone (#9)" in body
    assert "<details>" not in body


# Git sets GIT_INDEX_FILE and GIT_DIR for hooks; a test repository must not inherit them.
CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        env=CLEAN_ENV,
    )


def _notes(repo: Path, tag: str) -> str:
    return subprocess.run(
        [sys.executable, str(SCRIPT), tag, "--repository", "o/r"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=CLEAN_ENV,
    ).stdout


def test_a_second_tag_on_the_same_commit_reports_no_changes(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "feat: first")
    _git(tmp_path, "tag", "v1.0.0")
    _git(tmp_path, "tag", "-a", "v1.0.1", "-m", "release")
    out = _notes(tmp_path, "v1.0.1")
    assert "No changes since the previous tag." in out
    assert "feat: first" not in out


def test_the_first_tag_lists_the_whole_history(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "feat: first")
    _git(tmp_path, "tag", "v1.0.0")
    out = _notes(tmp_path, "v1.0.0")
    assert "- feat: first" in out
    assert "compare" not in out


def test_only_commits_since_the_previous_tag_are_listed_even_if_it_is_not_a_version(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "feat: before the old tag")
    _git(tmp_path, "tag", "classic-final")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "fix: after the old tag")
    _git(tmp_path, "tag", "-a", "v2.0.0", "-m", "release")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "feat: after the release")

    out = _notes(tmp_path, "v2.0.0")
    assert "- fix: after the old tag" in out
    assert "before the old tag" not in out
    assert "after the release" not in out
    assert "classic-final...v2.0.0" in out


def test_the_release_workflow_builds_its_notes_with_the_script() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["release"]["steps"]
    by_name = {step.get("name"): step for step in steps}
    assert "scripts/release/release_notes.py" in by_name["Write release notes"]["run"]
    release = by_name["Create GitHub Release"]["with"]
    assert release["body_path"] == "release-notes.md"
    assert "body" not in release, "an inline body would replace the generated notes"
    checkout = by_name["Checkout code"]["with"]
    assert checkout["fetch-depth"] == 0, "the script needs the history and the tags"
