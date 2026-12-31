"""The vLLM autoscaling example must agree with the objects it depends on.

A ScaledObject is only checked by the cluster: a wrong target name, a query
that returns several series, or a target above what one replica can hold all
apply cleanly and then never scale. Each of those is pinned here against the
manifest it has to match (JDH-400).
"""

import json
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_DIR = REPO_ROOT / "examples/llm-inference"
KARPENTER = REPO_ROOT / "infrastructure/terraform/modules/aws-platform/karpenter.tf"
BOARD_SCRIPT = REPO_ROOT / "scripts/dashboards/llm_serving_board.py"
AUTOSCALER_CLASS = "serving.kserve.io/autoscalerClass"


def scaled_object() -> dict:
    docs = [d for d in yaml.safe_load_all((EXAMPLE_DIR / "autoscaling.yaml").read_text()) if d]
    assert [d["kind"] for d in docs] == ["ScaledObject"]
    return docs[0]


def inference_services() -> dict[str, dict]:
    docs = yaml.safe_load_all((EXAMPLE_DIR / "kserve-vllm.yaml").read_text())
    return {d["metadata"]["name"]: d for d in docs if d and d["kind"] == "InferenceService"}


def scaled_service() -> dict:
    target = scaled_object()["spec"]["scaleTargetRef"]["name"]
    assert target.endswith("-predictor"), "KServe names the Deployment <isvc>-predictor"
    return inference_services()[target.removesuffix("-predictor")]


def trigger() -> dict:
    triggers = scaled_object()["spec"]["triggers"]
    assert len(triggers) == 1
    return triggers[0]


def test_target_is_a_predictor_in_the_same_namespace() -> None:
    assert scaled_service()["metadata"]["namespace"] == scaled_object()["metadata"]["namespace"]


def test_kserve_leaves_scaling_to_the_scaled_object() -> None:
    # With the default class KServe creates its own HPA on the Deployment and
    # KEDA's webhook rejects the ScaledObject; with "none" KServe sets the
    # replica count itself and undoes every scale-out.
    assert scaled_service()["metadata"]["annotations"][AUTOSCALER_CLASS] == "external"


def test_only_the_scaled_service_opts_out_of_the_kserve_hpa() -> None:
    scaled = scaled_service()["metadata"]["name"]
    for name, isvc in inference_services().items():
        if name != scaled:
            assert AUTOSCALER_CLASS not in isvc["metadata"].get("annotations", {}), name


def test_replicas_fit_the_gpu_pool() -> None:
    spec = scaled_object()["spec"]
    gpu_limit = int(re.search(r'nvidia\.com/gpu:\s*"?(\d+)', KARPENTER.read_text()).group(1))
    container = scaled_service()["spec"]["predictor"]["containers"][0]
    per_replica = int(container["resources"]["limits"]["nvidia.com/gpu"])
    assert 1 <= spec["minReplicaCount"] < spec["maxReplicaCount"]
    assert spec["maxReplicaCount"] * per_replica <= gpu_limit


def test_query_selects_the_scaled_service_and_returns_one_series() -> None:
    query = trigger()["metadata"]["query"]
    isvc = scaled_service()["metadata"]
    selectors = re.findall(r"\{([^}]*)\}", query)
    assert selectors, query
    for selector in selectors:
        assert f'inference_service="{isvc["name"]}"' in selector
        assert f'namespace="{isvc["namespace"]}"' in selector
    # KEDA's Prometheus scaler fails on more than one element: every vector
    # selector sits inside a sum() without a `by`.
    assert len(re.findall(r"sum\(vllm:", query)) == len(selectors)
    assert " by " not in query


def test_target_is_below_what_one_replica_runs_at_once() -> None:
    # At or above --max-num-seqs the second replica would be asked for only
    # after requests already queue on the first.
    args = scaled_service()["spec"]["predictor"]["containers"][0]["args"]
    max_num_seqs = next(int(a.split("=")[1]) for a in args if a.startswith("--max-num-seqs="))
    assert trigger()["metricType"] == "AverageValue"
    assert 0 < float(trigger()["metadata"]["threshold"]) < max_num_seqs


def test_board_draws_the_same_target() -> None:
    threshold = trigger()["metadata"]["threshold"]
    assert f'"vector({threshold})"' in BOARD_SCRIPT.read_text()


def test_a_failed_or_empty_query_holds_the_current_replicas() -> None:
    assert scaled_object()["spec"]["fallback"]["behavior"] == "currentReplicas"
    # KEDA's default turns an empty result into 0, which is a scale-in signal,
    # not a failure: only Ready pods are scraped.
    assert trigger()["metadata"]["ignoreNullValues"] == "false"


def test_kserve_cannot_mistake_the_keda_hpa_for_its_own() -> None:
    # KEDA copies the ScaledObject's labels to its HPA, and KServe deletes
    # HPAs carrying its own labels without checking the owner.
    labels = scaled_object()["metadata"].get("labels", {})
    assert not [key for key in labels if key.startswith("serving.kserve.io/")]
    assert "component" not in labels


def all_predictors() -> dict[str, dict]:
    found = {}
    for name in ("kserve-vllm.yaml", "kserve-vllm-s3.yaml"):
        for d in yaml.safe_load_all((EXAMPLE_DIR / name).read_text()):
            if d and d["kind"] == "InferenceService":
                found[d["metadata"]["name"]] = d["spec"]["predictor"]
    assert len(found) >= 4, sorted(found)
    return found


def test_every_predictor_waits_before_it_stops_and_the_sidecar_waits_as_long() -> None:
    # Scale-in deletes a pod that is still streaming replies (7 of 4,000
    # failed on 2026-12-23). The wait is only a drain if no container gets
    # its stop signal during it: nginx stops listening when it gets one, so a sidecar
    # with a shorter wait, or none, undoes the one on vLLM.
    for name, predictor in all_predictors().items():
        waits = {
            c["name"]: c["lifecycle"]["preStop"]["sleep"]["seconds"]
            for c in predictor["containers"]
        }
        assert set(waits) == {"kserve-container", "route-allowlist"}, name
        assert len(set(waits.values())) == 1, (name, waits)
        wait = waits["kserve-container"]
        grace = predictor["terminationGracePeriodSeconds"]
        # The grace period runs from the deletion, the wait included: what is
        # left after it is all vLLM has to exit before SIGKILL.
        assert grace - wait >= 30, name
        # A spot reclaim gives two minutes' notice; the pod must be gone by then.
        assert grace <= 120, name


def test_the_wait_covers_the_slowest_request_measured() -> None:
    # The closed-loop benchmark of the three models, the runs the manifest's
    # comment cites. An open-loop sweep is meant to end past saturation, where
    # latency is a growing queue and not a request length to wait out.
    slowest = max(
        level["latency_p95_s"]
        for name in ("bf16", "awq", "1p5b")
        for level in json.loads((EXAMPLE_DIR / "results" / f"{name}.json").read_text())["levels"]
    )
    for name, predictor in all_predictors().items():
        wait = predictor["containers"][0]["lifecycle"]["preStop"]["sleep"]["seconds"]
        assert wait >= 2 * slowest, (name, wait, slowest)
