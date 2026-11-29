"""Example workloads must fit the LimitRange of the namespace they deploy to.

The LimitRanger rejects a pod whose container asks for less than `min` or more
than `max`. For an InferenceService that shows up only as a FailedCreate event
on the ReplicaSet: the object applies, no pod appears, and nothing in CI says
why. A sidecar requesting 32Mi under the mlops minimum of 64Mi got as far as
review that way (JDH-421).
"""

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
LIMITS_FILE = REPO_ROOT / "infrastructure/kubernetes/resource-quotas.yaml"
EXAMPLES = sorted((REPO_ROOT / "examples").rglob("*.yaml"))

SUFFIXES = {"m": 1e-3, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}


def quantity(value: object) -> float:
    """A Kubernetes cpu or memory quantity as a number (cores or bytes)."""
    text = str(value)
    for suffix, factor in SUFFIXES.items():
        if text.endswith(suffix):
            return float(text[: -len(suffix)]) * factor
    return float(text)


def container_bounds() -> dict[str, dict]:
    """namespace -> the LimitRange item of type Container."""
    bounds = {}
    for doc in yaml.safe_load_all(LIMITS_FILE.read_text()):
        if doc and doc.get("kind") == "LimitRange":
            for item in doc["spec"]["limits"]:
                if item["type"] == "Container":
                    bounds[doc["metadata"]["namespace"]] = item
    return bounds


def example_containers() -> list[tuple[str, str, dict]]:
    """(id, namespace, container) for every predictor and transformer container."""
    found = []
    for path in EXAMPLES:
        for doc in yaml.safe_load_all(path.read_text()):
            if not doc or doc.get("kind") != "InferenceService":
                continue
            namespace = doc["metadata"].get("namespace", "default")
            for component in ("predictor", "transformer"):
                spec = doc["spec"].get(component) or {}
                for container in (spec.get("initContainers") or []) + (
                    spec.get("containers") or []
                ):
                    name = f"{path.name}:{doc['metadata']['name']}:{container['name']}"
                    found.append((name, namespace, container))
    return found


CONTAINERS = example_containers()


def test_the_scan_finds_the_vllm_sidecar() -> None:
    names = [name for name, _, _ in CONTAINERS]
    assert any(name.endswith(":route-allowlist") for name in names), names
    assert "mlops" in container_bounds()


@pytest.mark.parametrize(
    "namespace, container", [pytest.param(ns, c, id=name) for name, ns, c in CONTAINERS]
)
def test_container_resources_are_inside_the_namespace_limitrange(
    namespace: str, container: dict
) -> None:
    bounds = container_bounds().get(namespace)
    if bounds is None:
        pytest.skip(f"no LimitRange for namespace {namespace}")
    resources = container.get("resources") or {}
    for kind in ("requests", "limits"):
        for resource, value in (resources.get(kind) or {}).items():
            low = bounds.get("min", {}).get(resource)
            high = bounds.get("max", {}).get(resource)
            if low is not None:
                assert quantity(value) >= quantity(low), (
                    f"{kind}.{resource} {value} is below the {namespace} minimum {low}"
                )
            if high is not None:
                assert quantity(value) <= quantity(high), (
                    f"{kind}.{resource} {value} is above the {namespace} maximum {high}"
                )


def test_quantities() -> None:
    assert quantity("50m") == 0.05
    assert quantity("3") == 3.0
    assert quantity("64Mi") == 64 * 2**20
    assert quantity("14Gi") > quantity("128Mi")
