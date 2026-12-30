"""The in-cluster benchmark Jobs must be admissible and must hit a real target.

A Job that Kyverno or the LimitRange rejects applies cleanly and then never
creates its pod, and a Job aimed at a Service name that does not exist burns
a paid session finding that out. Each of those is pinned here against the
manifest or policy it has to match.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "benchmark"))

from llm_bench import level_schedule, parse_rates, parse_shapes  # noqa: E402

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


def is_open_loop(job: dict) -> bool:
    return "ARRIVAL_RATES" in env(job)


# The autoscaling runs hold a number of clients; the benchmark sweeps send at
# a set rate. One pod template, two command lines.
CLOSED_JOBS = [job for job in JOBS if not is_open_loop(job)]
OPEN_JOBS = [job for job in JOBS if is_open_loop(job)]


def flags(job: dict) -> set[str]:
    return set(re.findall(r"(--[a-z][a-z-]+)", container(job)["args"][0]))


def predictors() -> dict[str, dict]:
    return {
        d["metadata"]["name"]: d
        for d in docs(EXAMPLE_DIR / "kserve-vllm.yaml")
        if d["kind"] == "InferenceService"
    }


def test_there_is_one_job_per_run() -> None:
    def runs(jobs: list[dict]) -> list[str]:
        return [job["metadata"]["labels"]["mlops.io/bench-run"] for job in jobs]

    assert runs(CLOSED_JOBS) == ["below-target", "scale-out", "two-replicas", "scale-in"]
    assert runs(OPEN_JOBS) == ["open-bf16", "open-awq"]
    assert len({job["metadata"]["name"] for job in JOBS}) == len(JOBS)
    for job in JOBS:
        # The Job is picked with -l, and the pod carries the same label.
        run = job["metadata"]["labels"]["mlops.io/bench-run"]
        assert job["metadata"]["name"] == f"llm-bench-{run}"
        assert job["spec"]["template"]["metadata"]["labels"]["mlops.io/bench-run"] == run


def normalised(job: dict, load: dict[str, str]) -> str:
    """The Job as text, with its run name and its load settings blanked."""
    run = job["metadata"]["labels"]["mlops.io/bench-run"]
    text = yaml.safe_dump(job, sort_keys=True).replace(run, "RUN")
    for name, pattern in load.items():
        text, count = re.subn(rf"(- name: {name}\n\s+value: ){pattern}\n", r"\1X\n", text)
        assert count == 1, (run, name)
    return text


def test_autoscaling_jobs_differ_only_in_run_name_and_load() -> None:
    # Four copies of one pod template: a fix applied to one and not the others
    # would be invisible in review.
    load = {"CONCURRENCY": r"'\d+'", "REQUESTS": r"'\d+'"}
    assert len({normalised(job, load) for job in CLOSED_JOBS}) == 1


def test_open_loop_jobs_differ_only_in_run_name_target_and_rates() -> None:
    load = {"ARRIVAL_RATES": r"\S+", "BASE_URL": r"\S+", "MODEL": r"\S+"}
    assert len({normalised(job, load) for job in OPEN_JOBS}) == 1


def test_open_and_closed_jobs_share_everything_but_the_load_flags() -> None:
    # Six copies of one pod: the two kinds may differ in the command line and
    # the variables that feed it, and in nothing else.
    def shell(job: dict) -> str:
        script = container(job)["args"][0]
        text, count = re.subn(r"\n\s+--(?:concurrency|arrival-rate) [^\n]+\n", "\nLOAD\n", script)
        assert count == 1, script
        return text

    def outside_the_load(job: dict) -> str:
        run = job["metadata"]["labels"]["mlops.io/bench-run"]
        spec = container(job)
        fixed = {k: v for k, v in spec.items() if k not in ("args", "env")}
        kept = [e for e in spec["env"] if e["name"] in ("SHAPES", "GPU_HOURLY_USD", "VLLM_API_KEY")]
        assert len(kept) == 3
        pod = {**job["spec"]["template"]["spec"], "containers": [fixed]}
        rest = {
            **job,
            "spec": {**job["spec"], "template": {**job["spec"]["template"], "spec": pod}},
        }
        return yaml.safe_dump([rest, kept, shell(job)], sort_keys=True).replace(run, "RUN")

    assert len({outside_the_load(job) for job in JOBS}) == 1
    closed, opened = flags(CLOSED_JOBS[0]), flags(OPEN_JOBS[0])
    assert closed - opened == {"--concurrency", "--requests-per-level"}
    assert opened - closed == {"--arrival-rate", "--duration-s"}


@pytest.mark.parametrize("job", JOBS, ids=lambda j: j["metadata"]["name"])
def test_every_flag_exists_in_the_harness(job: dict) -> None:
    harness = (REPO_ROOT / "scripts/benchmark/llm_bench.py").read_text()
    assert flags(job) >= {"--base-url", "--output-json", "--output-md"}
    for flag in flags(job):
        assert f'"{flag}"' in harness, flag


def test_the_pinned_image_was_built_from_a_harness_with_every_flag() -> None:
    # The tag is the commit the image was built from. A flag added to a Job
    # without repointing the tag is an argparse error inside the pod, found
    # during a paid session. Needs that commit in the clone; CI checks out
    # one commit, so this runs on a developer's machine and is skipped there.
    tags = {container(job)["image"].rsplit(":", 1)[1] for job in JOBS}
    assert len(tags) == 1, tags
    shown = subprocess.run(  # noqa: S603
        ["git", "show", f"{tags.pop()}:scripts/benchmark/llm_bench.py"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode != 0:
        pytest.skip("the tagged commit is not in this clone")
    for job in JOBS:
        for flag in flags(job):
            assert f'"{flag}"' in shown.stdout, flag


def test_readme_quotes_the_request_counts_in_the_manifest() -> None:
    readme = (EXAMPLE_DIR / "README.md").read_text()
    for job in CLOSED_JOBS:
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


@pytest.mark.parametrize("job", CLOSED_JOBS, ids=lambda j: j["metadata"]["name"])
def test_requests_are_whole_rounds_of_the_concurrency(job: dict) -> None:
    values = env(job)
    assert int(values["REQUESTS"]) % int(values["CONCURRENCY"]) == 0


@pytest.mark.parametrize("job", OPEN_JOBS, ids=lambda j: j["metadata"]["name"])
def test_open_loop_sweep_is_one_the_harness_accepts_and_fits_the_deadline(job: dict) -> None:
    values = env(job)
    rates = parse_rates(values["ARRIVAL_RATES"])
    assert rates == sorted(set(rates)), "rates rise, so the sweep ends at saturation"
    duration = float(values["DURATION_S"])
    assert duration > 0
    # The schedule the harness will draw (default seed) has enough requests
    # at the lowest rate for a 95th percentile to mean something.
    assert len(level_schedule(1, rates[0], duration)) >= 30
    # Arrivals alone, for every shape and rate, in at most half the deadline:
    # the rest is for the replies still open when each level's arrivals stop.
    shapes = parse_shapes(values["SHAPES"])
    assert len(shapes) * len(rates) * duration <= job["spec"]["activeDeadlineSeconds"] / 2


@pytest.mark.parametrize("job", OPEN_JOBS, ids=lambda j: j["metadata"]["name"])
def test_open_loop_rates_bracket_the_closed_loop_result_for_that_model(job: dict) -> None:
    # The comments in the manifest say the sweep starts under what the model
    # did inside the latency target and ends over what it did at 16 clients.
    # Those are the committed 2026-11-29 results for the same shape.
    values = env(job)
    assert values["SHAPES"] == "512:256"
    results = [
        json.loads(path.read_text())
        for path in sorted((EXAMPLE_DIR / "results").glob("*.json"))
        if not path.name.startswith("autoscaling-")
    ]
    # Closed-loop runs only: the sweeps' own results will land beside them.
    run = next(r for r in results if r["model"] == values["MODEL"] and r.get("load") != "open")
    levels = {
        level["concurrency"]: level
        for level in run["levels"]
        if (level["input_len"], level["output_len"]) == (512, 256)
    }
    rates = parse_rates(values["ARRIVAL_RATES"])
    assert levels[4]["slo_attainment"] == 1.0
    assert rates[0] < levels[4]["requests_per_s"]
    assert rates[-1] > 2 * levels[16]["requests_per_s"]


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
