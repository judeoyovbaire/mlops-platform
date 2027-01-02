"""Renovate must be able to see the pins it has rules for.

Two blind spots went unnoticed for weeks because nothing fails when Renovate
skips a file: the recommended preset ignores every `examples/` directory, so
the vLLM and nginx rules never ran (vLLM sat four minor releases behind), and
the weights lock's header used option forms Renovate's pip-compile manager
rejects. Both are pinned here against Renovate's documented behaviour; that
Renovate then opens the pull requests is only seen on its dashboard.
"""

import fnmatch
import json
import re
import shlex
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONFIG = json.loads((ROOT / "renovate.json").read_text())
EXAMPLES = sorted((ROOT / "examples/llm-inference").glob("*.yaml"))
SESSION_GATED = ("vllm/vllm-openai", "quay.io/nginx/nginx-unprivileged")


def example_managers() -> list[dict]:
    return [
        manager
        for manager in CONFIG["customManagers"]
        if any("examples/llm-inference" in pattern for pattern in manager["managerFilePatterns"])
    ]


def test_no_ignored_path_covers_the_examples() -> None:
    # config:recommended adds "**/examples/**"; a list here replaces the
    # preset's (ignorePaths is not merged), so the list must exist.
    assert "ignorePaths" in CONFIG
    for path in EXAMPLES:
        relative = path.relative_to(ROOT).as_posix()
        for pattern in CONFIG["ignorePaths"]:
            # With and without a leading "**/", so "examples/**" is caught too.
            glob = pattern.replace("**/", "*/")
            assert not fnmatch.fnmatch(f"/{relative}", glob), pattern
            assert not fnmatch.fnmatch(relative, glob), pattern
    # The fixtures under tests/ stay ignored: they pin images on purpose.
    assert "**/tests/**" in CONFIG["ignorePaths"]


def test_each_example_rule_finds_the_image_it_was_written_for() -> None:
    managers = example_managers()
    assert len(managers) == 2
    found: dict[str, set[str]] = {}
    for manager in managers:
        (file_pattern,) = manager["managerFilePatterns"]
        files = [
            path
            for path in EXAMPLES
            if re.search(file_pattern.strip("/"), path.relative_to(ROOT).as_posix())
        ]
        assert files, file_pattern
        for expression in manager["matchStrings"]:
            # Renovate's named groups are (?<name>...); Python's are (?P<name>...).
            regex = re.compile(expression.replace("(?<", "(?P<"))
            for path in files:
                for match in regex.finditer(path.read_text()):
                    found.setdefault(match["depName"], set()).add(match["currentValue"])
    assert set(found) == set(SESSION_GATED)
    # One version of each across the examples.
    assert all(len(versions) == 1 for versions in found.values()), found


def test_vllm_and_its_sidecar_are_never_automerged() -> None:
    # The rules were there all along and never applied, because the files
    # were ignored. A later rule wins in Renovate, so each has to come after
    # the rule that turns automerge on for patches, with none after it that
    # turns it back on.
    rules = CONFIG["packageRules"]
    patches = next(
        i
        for i, rule in enumerate(rules)
        if rule.get("automerge") is True and rule.get("matchUpdateTypes") == ["patch"]
    )
    for name in SESSION_GATED:
        gates = [i for i, rule in enumerate(rules) if rule.get("matchPackageNames") == [name]]
        assert len(gates) == 1, name
        (gate,) = gates
        assert gate > patches, name
        assert rules[gate]["automerge"] is False, name
        assert "gpu-session-required" in rules[gate]["labels"], name
        assert not any(rule.get("automerge") is True for rule in rules[gate + 1 :]), name


@pytest.mark.parametrize("stem", ["requirements", "requirements-stage"])
def test_the_weights_lock_header_is_a_command_renovate_accepts(stem: str) -> None:
    # Renovate's pip-compile manager re-runs the command in the header. It
    # takes options with a value only as --name=value and knows no -o.
    (patterns,) = [CONFIG["pip-compile"]["managerFilePatterns"]]
    lock = ROOT / f"scripts/weights/{stem}.txt"
    assert any(re.search(p.strip("/"), lock.relative_to(ROOT).as_posix()) for p in patterns)
    header = lock.read_text().splitlines()[1]
    assert header.startswith("#    uv pip compile ")
    args = shlex.split(header.removeprefix("#    uv pip compile "))
    options = [arg for arg in args if arg.startswith("-")]
    sources = [arg for arg in args if not arg.startswith("-")]
    assert sources == [f"scripts/weights/{stem}.in"]
    assert all(arg.startswith("--") for arg in options), options
    with_value = {arg.split("=")[0] for arg in options if "=" in arg}
    # The two that take a value are written with "="; the Dockerfile installs
    # with --require-hashes, so the lock has to carry them.
    assert {"--python-version", "--output-file"} <= with_value
    assert f"--output-file=scripts/weights/{stem}.txt" in options
    assert "--generate-hashes" in options
    # The comment that tells a person how to regenerate it says the same.
    recipe = " ".join(
        line.lstrip("# ").rstrip("\\").strip()
        for line in (ROOT / f"scripts/weights/{stem}.in").read_text().splitlines()
        if line.startswith("#")
    )
    assert header.removeprefix("#    ") in " ".join(recipe.split())
