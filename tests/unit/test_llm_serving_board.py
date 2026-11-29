"""The committed LLM serving board must be what its generator writes.

The ConfigMap is generated (scripts/dashboards/llm_serving_board.py). A hand
edit to the YAML would be lost on the next run, and an edit to the script that
is not written out would never reach the cluster.
"""

import json
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "dashboards"))

import llm_serving_board as board


def exprs() -> list[str]:
    return [t["expr"] for panel in board.build()["panels"] for t in panel.get("targets", [])]


def test_committed_board_matches_the_generator() -> None:
    assert board.OUTPUT.read_text() == board.render(), (
        "gpu-dashboard.yaml is out of date: run "
        "`uv run python scripts/dashboards/llm_serving_board.py`"
    )


def test_manifest_is_a_configmap_holding_valid_json() -> None:
    manifest = yaml.safe_load(board.render())
    assert manifest["kind"] == "ConfigMap"
    assert manifest["metadata"]["labels"]["grafana_dashboard"] == "1"
    dashboard = json.loads(manifest["data"]["gpu-monitoring.json"])
    assert dashboard == board.build()
    ids = [panel["id"] for panel in dashboard["panels"]]
    assert ids == list(range(1, len(ids) + 1))


def test_all_services_does_not_match_series_without_the_label() -> None:
    # 2026-11-29: a second scrape job produced vllm: series with no
    # inference_service label, and ".*" counted them a second time.
    variable = board.build()["templating"]["list"][0]
    assert variable["name"] == "isvc" and variable["allValue"] == ".+"
    unselected = re.compile(r'vllm:\w+(?!\w)(?!\{inference_service=~"\$isvc")')
    for expr in exprs():
        assert not unselected.search(expr), expr


def test_the_selector_check_catches_a_bare_metric() -> None:
    unselected = re.compile(r'vllm:\w+(?!\w)(?!\{inference_service=~"\$isvc")')
    assert unselected.search("sum(vllm:num_requests_waiting)")
    assert unselected.search('sum(vllm:num_requests_waiting{engine="0"})')
    assert not unselected.search('sum(vllm:num_requests_waiting{inference_service=~"$isvc"})')


def cost_panels() -> list[dict]:
    return [p for p in board.build()["panels"] if p["title"].startswith("Cost per")]


def test_cost_per_mtok_is_empty_below_one_token_per_second() -> None:
    panels = cost_panels()
    assert {p["type"] for p in panels} == {"stat", "timeseries"}
    for panel in panels:
        assert "> 1) * 3600) * 1e6" in panel["targets"][0]["expr"]


def test_cost_tile_asks_for_the_value_now() -> None:
    # A stat tile on a range query keeps the last point it saw: after a run it
    # would sit on the worst value (the rate decaying through the floor).
    tile = next(p for p in cost_panels() if p["type"] == "stat")
    assert tile["targets"][0]["instant"] is True


def test_cost_chart_is_on_a_log_scale() -> None:
    chart = next(p for p in cost_panels() if p["type"] == "timeseries")
    assert chart["fieldConfig"]["defaults"]["custom"]["scaleDistribution"] == {
        "type": "log",
        "log": 10,
    }


def test_node_labels_come_from_kube_state_metrics_only() -> None:
    # 2026-11-29: OpenCost's kube_node_labels doubled the cost per hour.
    using = [expr for expr in exprs() if "kube_node_labels" in expr]
    assert using, "no panel reads the node labels; the cost panels are gone"
    for expr in using:
        assert expr.count("kube_node_labels") == expr.count(
            'kube_node_labels{job="kube-state-metrics"'
        ), expr


def test_expressions_have_balanced_brackets() -> None:
    for expr in exprs():
        for opening, closing in ("()", "{}", "[]"):
            assert expr.count(opening) == expr.count(closing), expr
