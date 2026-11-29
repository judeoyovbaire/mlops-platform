"""The in-cluster benchmark Jobs must be admissible and must hit a real target.

A Job that Kyverno or the LimitRange rejects applies cleanly and then never
creates its pod, and a Job aimed at a Service name that does not exist burns
a paid session finding that out. Each of those is pinned here against the
manifest or policy it has to match.
"""

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_DIR = REPO_ROOT / "examples/llm-inference"
NETWORK_POLICIES = REPO_ROOT / "infrastructure/kubernetes/network-policies.yaml"
SIGNATURE_POLICY = REPO_ROOT / "infrastructure/kubernetes/governance/image-signature-policy.yaml"
LIMITS_FILE = REPO_ROOT / "infrastructure/kubernetes/resource-quotas.yaml"

SIGNED_IMAGE = re.compile(r"^ghcr\.io/judeoyovbaire/mlops-platform/llm-bench:[0-9a-f]{7}$")


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


JOBS = [d for d in docs(EXAMPLE_DIR / "bench-job.yaml") if d["kind"] == "Job"]


def container(job: dict) -> dict:
    containers = job["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    return containers[0]


def env(job: dict) -> dict[str, str]:
    return {e["name"]: e.get("value", "") for e in container(job)["env"]}


def predictors() -> dict[str, dict]:
    return {
        d["metadata"]["name"]: d
        for d in docs(EXAMPLE_DIR / "kserve-vllm.yaml")
        if d["kind"] == "InferenceService"
    }


def test_there_is_one_job_per_autoscaling_run() -> None:
    runs = [job["metadata"]["labels"]["mlops.io/bench-run"] for job in JOBS]
    assert runs == ["below-target", "scale-out", "two-replicas", "scale-in"]
    assert len({job["metadata"]["name"] for job in JOBS}) == len(JOBS)


def test_jobs_differ_only_in_run_name_and_load() -> None:
    # Four copies of one pod template: a fix applied to one and not the others
    # would be invisible in review.
    def normalised(job: dict) -> str:
        run = job["metadata"]["labels"]["mlops.io/bench-run"]
        text = yaml.safe_dump(job, sort_keys=True).replace(run, "RUN")
        for name in ("CONCURRENCY", "REQUESTS"):
            text = re.sub(rf"(- name: {name}\n\s+value: )'\d+'", r"\1'N'", text)
        return text

    assert len({normalised(job) for job in JOBS}) == 1


def test_every_flag_exists_in_the_harness() -> None:
    # The image is pinned to an older commit than this tree may be; at least
    # the flags the Jobs pass must still be ones the harness defines.
    harness = (REPO_ROOT / "scripts/benchmark/llm_bench.py").read_text()
    flags = set(re.findall(r"(--[a-z][a-z-]+)", container(JOBS[0])["args"][0]))
    assert flags >= {"--base-url", "--output-json", "--output-md"}
    for flag in flags:
        assert f'"{flag}"' in harness, flag


def test_readme_quotes_the_request_counts_in_the_manifest() -> None:
    readme = (EXAMPLE_DIR / "README.md").read_text()
    for job in JOBS:
        assert f"{int(env(job)['REQUESTS']):,}" in readme


@pytest.mark.parametrize("job", JOBS, ids=lambda j: j["metadata"]["name"])
def test_image_is_the_signed_one_at_an_immutable_tag(job: dict) -> None:
    image = container(job)["image"]
    assert SIGNED_IMAGE.match(image), image
    references = [
        ref
        for policy in docs(SIGNATURE_POLICY)
        for rule in policy["spec"]["rules"]
        for entry in rule.get("verifyImages", [])
        for ref in entry["imageReferences"]
    ]
    assert any(image.startswith(ref.rstrip("*")) for ref in references)


@pytest.mark.parametrize("job", JOBS, ids=lambda j: j["metadata"]["name"])
def test_target_is_a_predictor_service_and_its_served_model(job: dict) -> None:
    values = env(job)
    match = re.fullmatch(r"http://(.+)-predictor\.mlops\.svc\.cluster\.local", values["BASE_URL"])
    assert match, values["BASE_URL"]
    isvc = predictors()[match.group(1)]
    args = isvc["spec"]["predictor"]["containers"][0]["args"]
    assert f"--served-model-name={values['MODEL']}" in args


@pytest.mark.parametrize("job", JOBS, ids=lambda j: j["metadata"]["name"])
def test_requests_are_whole_rounds_of_the_concurrency(job: dict) -> None:
    values = env(job)
    assert int(values["REQUESTS"]) % int(values["CONCURRENCY"]) == 0


@pytest.mark.parametrize("job", JOBS, ids=lambda j: j["metadata"]["name"])
def test_api_key_comes_from_the_secret_the_predictors_use(job: dict) -> None:
    key = next(e for e in container(job)["env"] if e["name"] == "VLLM_API_KEY")
    assert key["valueFrom"]["secretKeyRef"] == {"name": "vllm-api-key", "key": "api-key"}
    assert "value" not in key


@pytest.mark.parametrize("job", JOBS, ids=lambda j: j["metadata"]["name"])
def test_pod_is_locked_down_and_writes_only_to_its_volume(job: dict) -> None:
    # ci-cd.yaml smokes the image non-root, read-only and without capabilities
    # (its entrypoint only, not this sh wrapper).
    pod = job["spec"]["template"]["spec"]
    ctx = container(job)["securityContext"]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 1000
    assert ctx["readOnlyRootFilesystem"] is True
    assert ctx["allowPrivilegeEscalation"] is False
    assert ctx["capabilities"]["drop"] == ["ALL"]
    # The harness writes its reports; the only writable path is the volume.
    mounts = {m["name"]: m["mountPath"] for m in container(job)["volumeMounts"]}
    assert mounts == {"out": "/out"}
    assert "--output-json /out/run.json" in container(job)["args"][0]


@pytest.mark.parametrize("job", JOBS, ids=lambda j: j["metadata"]["name"])
def test_resources_have_limits_inside_the_namespace_limitrange(job: dict) -> None:
    resources = container(job)["resources"]
    assert set(resources["limits"]) == {"cpu", "memory"}  # require-resource-limits
    limit_range = next(
        item
        for d in docs(LIMITS_FILE)
        if d["kind"] == "LimitRange" and d["metadata"]["namespace"] == "mlops"
        for item in d["spec"]["limits"]
        if item["type"] == "Container"
    )
    units = {"m": 1e-3, "Mi": 2**20, "Gi": 2**30}

    def quantity(text: str) -> float:
        for suffix, factor in units.items():
            if text.endswith(suffix):
                return float(text[: -len(suffix)]) * factor
        return float(text)

    for kind in ("requests", "limits"):
        for resource, value in resources[kind].items():
            assert quantity(limit_range["min"][resource]) <= quantity(value)
            assert quantity(value) <= quantity(limit_range["max"][resource])


def test_network_policy_lets_the_job_reach_the_predictors() -> None:
    policy = next(
        d for d in docs(NETWORK_POLICIES) if d["metadata"]["name"] == "allow-bench-egress"
    )
    selector = policy["spec"]["podSelector"]["matchLabels"]
    for job in JOBS:
        labels = job["spec"]["template"]["metadata"]["labels"]
        assert selector.items() <= labels.items()
    rule = policy["spec"]["egress"][0]
    assert rule["ports"] == [{"protocol": "TCP", "port": 8080}]
    # One peer must equal the selector KServe gives the predictor Service
    # (app: isvc.<name>-predictor): the Jobs call the Service, not pod IPs.
    service_selectors = [peer["podSelector"].get("matchLabels") for peer in rule["to"]]
    for job in JOBS:
        host = env(job)["BASE_URL"].removeprefix("http://").split(".")[0]
        assert {"app": f"isvc.{host}"} in service_selectors
