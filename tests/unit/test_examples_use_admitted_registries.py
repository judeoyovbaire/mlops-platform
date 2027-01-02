"""Example workloads must use images the registry policy admits.

`restrict-image-registries` (Kyverno, Enforce, namespaces mlops and kserve)
lives in Terraform, not under infrastructure/kubernetes/governance, so the
Kyverno CLI tests never apply it. On 2026-11-29 it rejected the vLLM pods on
the live cluster because their sidecar came from docker.io/nginxinc; the
InferenceService applied cleanly and only its Deployment was denied.
"""

import fnmatch
import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_FILE = REPO_ROOT / "infrastructure/terraform/modules/aws-platform/kyverno.tf"
POLICY_NAMESPACES = {"mlops", "kserve"}
EXAMPLES = sorted((REPO_ROOT / "examples").rglob("*.yaml"))
SESSION_ENTRY = "${local.session_registry_entry}"
SESSION_URL = "${var.eks.session_image_repository_url}"


def allowed_patterns() -> list[str]:
    """The `a | b | c` image pattern of the restrict-image-registries policy."""
    text = POLICY_FILE.read_text()
    policy = text[text.index("name: restrict-image-registries") :]
    match = re.search(r'- image: "([^"]+)"', policy)
    assert match, "image pattern of restrict-image-registries not found"
    # The list ends with a Terraform expression that is empty unless the
    # session repository exists; test_the_session_entry_* cover what it adds.
    assert match.group(1).endswith(SESSION_ENTRY), "the session entry must end the list"
    fixed = match.group(1).removesuffix(SESSION_ENTRY)
    assert "${" not in fixed, f"another Terraform expression in the list: {fixed}"
    return [pattern.strip() for pattern in fixed.split("|")]


def session_entries() -> list[str]:
    """The entries local.session_registry_entry appends when the repository exists."""
    match = re.search(
        r"session_registry_entry = try\(var\.eks\.session_image_repository_url, null\) == null"
        r' \? "" : "([^"\n]*)"\n',
        POLICY_FILE.read_text(),
    )
    assert match, "local.session_registry_entry not found, or no longer empty by default"
    assert match.group(1).startswith(" | "), "the entry must continue the `a | b` list"
    return [entry.strip() for entry in match.group(1).removeprefix(" | ").split("|")]


def example_images() -> list[tuple[str, str]]:
    """(id, image) for every container of an InferenceService or a Job in a policy namespace."""
    found = []
    for path in EXAMPLES:
        for doc in yaml.safe_load_all(path.read_text()):
            if not doc or doc.get("kind") not in ("InferenceService", "Job"):
                continue
            if doc["metadata"].get("namespace", "default") not in POLICY_NAMESPACES:
                continue
            if doc["kind"] == "Job":
                pod_specs = [doc["spec"]["template"]["spec"]]
            else:
                pod_specs = [doc["spec"].get(c) or {} for c in ("predictor", "transformer")]
            for spec in pod_specs:
                for container in (spec.get("initContainers") or []) + (
                    spec.get("containers") or []
                ):
                    name = f"{path.name}:{doc['metadata']['name']}:{container['name']}"
                    found.append((name, container["image"]))
    return found


IMAGES = example_images()


def admitted(image: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(image, pattern) for pattern in patterns)


def test_the_policy_pattern_is_read() -> None:
    patterns = allowed_patterns()
    assert "ghcr.io/judeoyovbaire/mlops-platform/*" in patterns and "quay.io/nginx/*" in patterns
    assert not admitted("ghcr.io/someone-else/anything:1.0", patterns)
    assert admitted("vllm/vllm-openai:v0.32.0", patterns)
    assert not admitted("nginxinc/nginx-unprivileged:1.31.7-alpine", patterns)
    assert not admitted("docker.io/library/nginx:1.31", patterns)


def test_the_scan_finds_the_vllm_pods() -> None:
    assert any(name.endswith(":route-allowlist") for name, _ in IMAGES), IMAGES


def test_the_scan_finds_the_bench_jobs() -> None:
    assert any(name.startswith("bench-job.yaml:") for name, _ in IMAGES), IMAGES


@pytest.mark.parametrize("image", [pytest.param(image, id=name) for name, image in IMAGES])
def test_example_image_comes_from_an_admitted_registry(image: str) -> None:
    assert admitted(image, allowed_patterns()), (
        f"{image} matches none of the registries restrict-image-registries allows"
    )


def test_init_and_ephemeral_containers_are_held_to_the_same_list() -> None:
    """The policy repeats the list for containers, initContainers and
    ephemeralContainers; a registry added to one and not the others would
    admit an image in one place and deny it in another."""
    text = POLICY_FILE.read_text()
    start = text.index("name: restrict-image-registries")
    policy = text[start : text.index("YAML", start)]
    lists = re.findall(r'- image: "([^"]+)"', policy)
    assert len(lists) == 3, f"expected the list three times, found {len(lists)}"
    assert len(set(lists)) == 1, "the three registry lists differ"
    for key in ("=(ephemeralContainers):", "=(initContainers):", "containers:"):
        assert key in policy, f"{key} missing from restrict-image-registries"


@pytest.mark.parametrize("image", [pytest.param(image, id=name) for name, image in IMAGES])
def test_example_image_has_a_tag_or_a_digest(image: str) -> None:
    """`disallow-latest-tag` (rule require-image-tag) denies an image name with
    neither: it would be pulled as :latest."""
    last_part = image.rsplit("/", 1)[-1]
    assert ":" in last_part or "@" in last_part, f"{image} has no tag and no digest"


def test_every_registry_entry_starts_with_a_literal() -> None:
    """Kyverno's `*` also matches `/` and `:`. An entry that begins with it,
    like the former `*.amazonaws.com/*`, admits any registry whose image path
    contains the rest (`evil.example:5000/x.amazonaws.com/img`). So: no
    wildcard except one `*` at the very end, after a `/` or a `:`; an entry
    with none names one image exactly."""
    for pattern in allowed_patterns():
        assert pattern[0].isalnum(), f"{pattern}: must start with a registry or organisation name"
        assert "?" not in pattern, f"{pattern}: no single-character wildcard"
        if "*" in pattern:
            prefix, _, rest = pattern.partition("*")
            assert rest == "", f"{pattern}: the only wildcard must be the last character"
            assert prefix[-1] in "/:", f"{pattern}: the wildcard must follow a '/' or a ':'"


def test_the_session_entry_adds_one_repository_by_tag_and_by_digest() -> None:
    """With the session ECR repository on (ADR-023) the list gains exactly two
    entries, both the whole repository URL followed by `:` or `@sha256:`, so
    nothing else in that registry is admitted. tests/policies/session-registry
    runs the cases against the Kyverno CLI."""
    assert session_entries() == [f"{SESSION_URL}:*", f"{SESSION_URL}@sha256:*"]


def test_the_session_entry_ends_all_three_lists() -> None:
    text = POLICY_FILE.read_text()
    start = text.index("name: restrict-image-registries")
    policy = text[start : text.index("YAML", start)]
    lists = re.findall(r'- image: "([^"]+)"', policy)
    assert len(lists) == 3 and len(set(lists)) == 1, "the three registry lists differ"
    assert all(entries.endswith(SESSION_ENTRY) for entries in lists)
    assert text.count(SESSION_ENTRY) == 3, "the entry is used outside the three lists"


def test_the_session_entries_follow_the_wildcard_rule() -> None:
    """The rule of test_every_registry_entry_starts_with_a_literal, with a
    repository URL in place of the Terraform expression."""
    url = "registry.example/cluster/vllm/vllm-openai"
    for entry in session_entries():
        pattern = entry.replace(SESSION_URL, url)
        assert "${" not in pattern and pattern.startswith(url), entry
        prefix, _, rest = pattern.partition("*")
        assert rest == "" and prefix[-1] == ":", entry
        assert "?" not in pattern
    patterns = [e.replace(SESSION_URL, url) for e in session_entries()]
    assert admitted(f"{url}:v0.32.0", patterns)
    assert admitted(f"{url}@sha256:abc", patterns)
    assert not admitted(f"{url}-extra:v1", patterns)
    assert not admitted(f"{url}/extra:v1", patterns)
    assert not admitted(f"evil.example/{url}:v1", patterns)
    assert not admitted("registry.example/cluster/other:1", patterns)
