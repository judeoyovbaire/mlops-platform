"""Write the list of changes for a release from the commits since the last tag.

Every change reaches main as one squash-merged pull request whose title is a
Conventional Commit, so the commit subjects between two tags are the list of
changes. They are grouped by type; dependency updates are folded away below
the rest, because there are many and few readers want them first.

The previous tag is the nearest other tag reachable from the one being
released, whatever its name: not every tag in this repository is a version.
A subject is printed as text: markup in it is escaped, and an @name does not
notify anyone.

    uv run python scripts/release/release_notes.py v2.1.0
"""

import argparse
import re
import subprocess
import sys

SUBJECT = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]*)\))?!?: ")
DEPENDENCY_SCOPES = {"deps", "renovate"}

# Section title, and the commit types it takes. Order is the order printed.
SECTIONS: list[tuple[str, set[str]]] = [
    ("Features", {"feat"}),
    ("Fixes", {"fix"}),
    ("Documentation", {"docs"}),
    ("Other changes", {"refactor", "perf", "test", "ci", "build", "chore", "style", "revert"}),
]
DEPENDENCIES = "Dependency updates"
UNSORTED = "Not a Conventional Commit"


def classify(subject: str) -> str:
    """The section a commit subject belongs in."""
    match = SUBJECT.match(subject)
    if match is None:
        return UNSORTED
    if match["scope"] in DEPENDENCY_SCOPES:
        return DEPENDENCIES
    for title, types in SECTIONS:
        if match["type"] in types:
            return title
    return UNSORTED


def as_text(subject: str) -> str:
    """The subject with HTML escaped and @mentions disarmed."""
    escaped = subject.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return escaped.replace("@", "@&#8203;")


def render(subjects: list[str], previous: str | None, tag: str, repository: str) -> str:
    """Markdown for the subjects, newest first as git log gives them."""
    grouped: dict[str, list[str]] = {}
    for subject in subjects:
        grouped.setdefault(classify(subject), []).append(subject)

    lines: list[str] = []
    for title in [title for title, _ in SECTIONS] + [UNSORTED]:
        if title in grouped:
            lines += [f"### {title}", ""]
            lines += [f"- {as_text(subject)}" for subject in grouped[title]]
            lines.append("")
    if DEPENDENCIES in grouped:
        updates = grouped[DEPENDENCIES]
        lines += ["<details>", f"<summary>{DEPENDENCIES} ({len(updates)})</summary>", ""]
        lines += [f"- {as_text(subject)}" for subject in updates]
        lines += ["", "</details>", ""]
    if not subjects:
        lines += ["No changes since the previous tag.", ""]
    if previous and repository:
        compare = f"https://github.com/{repository}/compare/{previous}...{tag}"
        lines.append(f"Full list of changes: [{previous}...{tag}]({compare})")
    return "\n".join(lines).rstrip() + "\n"


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def previous_tag(tag: str) -> str | None:
    """The nearest other tag at or before this one, or None for the first release."""
    found = subprocess.run(
        ["git", "describe", "--tags", "--abbrev=0", f"--exclude={tag}", tag],
        capture_output=True,
        text=True,
    )
    return found.stdout.strip() if found.returncode == 0 else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("tag", help="the tag being released")
    parser.add_argument("--repository", default="", help="owner/name, for the compare link")
    args = parser.parse_args()

    previous = previous_tag(args.tag)
    revisions = f"{previous}..{args.tag}" if previous else args.tag
    subjects = git("log", "--no-merges", "--format=%s", revisions).splitlines()
    sys.stdout.write(render(subjects, previous, args.tag, args.repository))
    return 0


if __name__ == "__main__":
    sys.exit(main())
