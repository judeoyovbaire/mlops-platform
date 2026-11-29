"""Generate the "LLM Serving on GPU" Grafana board (JDH-399).

The board is a ConfigMap whose JSON is long and repetitive, and its queries
have already been wrong twice in ways only a live cluster showed (the cost
join counted OpenCost's copy of kube_node_labels, and "All" matched an
unlabelled duplicate of every vllm: series). The queries live here, once, and
the ConfigMap is written from them:

    uv run python scripts/dashboards/llm_serving_board.py          # write
    uv run python scripts/dashboards/llm_serving_board.py --check  # compare

tests/unit/test_llm_serving_board.py fails when the committed file and this
script disagree, so edit the script, not the YAML.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
OUTPUT = REPO_ROOT / "infrastructure/kubernetes/dashboards/gpu-dashboard.yaml"

DATASOURCE = {"type": "prometheus", "uid": "prometheus"}
SERVICE = '{inference_service=~"$isvc"}'

# Hourly spot price of the running GPU nodes: Karpenter's price estimate for
# each node labelled node-type=gpu, matched on instance type, capacity type and
# zone. Node labels come from kube-state-metrics only; OpenCost publishes a
# second kube_node_labels and the join would count every node twice.
_GPU_NODES = (
    "label_replace(label_replace(label_replace("
    'kube_node_labels{job="kube-state-metrics", label_node_type="gpu"}, '
    '"instance_type", "$1", "label_node_kubernetes_io_instance_type", "(.+)"), '
    '"zone", "$1", "label_topology_kubernetes_io_zone", "(.+)"), '
    '"capacity_type", "$1", "label_karpenter_sh_capacity_type", "(.+)")'
)
_PRICE = (
    "max by (instance_type, capacity_type, zone) "
    "(karpenter_cloudprovider_instance_type_offering_price_estimate) "
    "* on (instance_type, capacity_type, zone) group_right() "
)
PRICE_ALL_GPU_NODES = f"sum({_PRICE}{_GPU_NODES})"
# Only the nodes that run a selected service: with two services up, all GPU
# nodes over one service's tokens would double its cost.
PRICE_SELECTED = f"sum({_PRICE}{_GPU_NODES} and on (node) vllm:num_requests_running{SERVICE})"
TOKEN_RATE = (
    f"(sum(rate(vllm:prompt_tokens_total{SERVICE}[5m])) "
    f"+ sum(rate(vllm:generation_tokens_total{SERVICE}[5m])))"
)
# Empty below one token per second: a node that has only just started serving
# would otherwise show thousands of dollars per million tokens.
COST_PER_MTOK = f"{PRICE_SELECTED} / (({TOKEN_RATE} > 1) * 3600) * 1e6"

HEADER = """\
# LLM serving on GPU (JDH-399): vLLM latency, queue and KV cache next to the
# DCGM series of the GPU underneath and the spot price Karpenter reports.
# Written by scripts/dashboards/llm_serving_board.py: edit that script, not
# this file (tests/unit/test_llm_serving_board.py compares the two).
# Metric names are those of dcgm-exporter 4.9 (ratio and byte units) and vLLM
# v0.32; tests/unit/test_gpu_metric_names.py fails on any series those
# versions do not expose, including in comments and panel descriptions.
apiVersion: v1
kind: ConfigMap
metadata:
  name: gpu-monitoring-dashboard
  namespace: monitoring
  labels:
    grafana_dashboard: "1"
  annotations:
    grafana_folder: "MLOps"
data:
  gpu-monitoring.json: |
"""


def quantile(q: float, metric: str, by_service: bool = True) -> str:
    """histogram_quantile over a vLLM histogram, per service or over all selected."""
    group = "le, inference_service" if by_service else "le"
    return f"histogram_quantile({q}, sum by ({group}) (rate({metric}_bucket{SERVICE}[5m])))"


def steps(warn: float, critical: float) -> list[dict[str, Any]]:
    return [
        {"color": "green", "value": None},
        {"color": "yellow", "value": warn},
        {"color": "red", "value": critical},
    ]


class Board:
    """Collects panels and numbers them in the order they are added."""

    def __init__(self) -> None:
        self.panels: list[dict[str, Any]] = []

    def _add(self, panel: dict[str, Any], description: str | None) -> None:
        panel["id"] = len(self.panels) + 1
        if description:
            panel["description"] = description
        self.panels.append(panel)

    def row(self, title: str, y: int) -> None:
        self._add(
            {
                "collapsed": False,
                "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
                "panels": [],
                "title": title,
                "type": "row",
            },
            None,
        )

    def stat(
        self,
        title: str,
        expr: str,
        unit: str,
        x: int,
        y: int,
        *,
        description: str | None = None,
        thresholds: list[dict[str, Any]] | None = None,
        decimals: int | None = None,
        instant: bool = False,
    ) -> None:
        """A single-value tile. `instant` asks for the value now instead of
        the last point in the time range: a tile over a query that goes empty
        would otherwise keep showing the last value it had, for up to the
        whole range."""
        target: dict[str, Any] = {"expr": expr, "refId": "A"}
        if instant:
            target["instant"] = True
        defaults: dict[str, Any] = {
            "color": {"mode": "thresholds"},
            "unit": unit,
            "thresholds": {
                "mode": "absolute",
                "steps": thresholds or [{"color": "green", "value": None}],
            },
        }
        if decimals is not None:
            defaults["decimals"] = decimals
        self._add(
            {
                "datasource": DATASOURCE,
                "fieldConfig": {"defaults": defaults, "overrides": []},
                "gridPos": {"h": 4, "w": 4, "x": x, "y": y},
                "options": {
                    "colorMode": "value",
                    "graphMode": "none" if instant else "area",
                    "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                },
                "targets": [target],
                "title": title,
                "type": "stat",
            },
            description,
        )

    def timeseries(
        self,
        title: str,
        targets: list[tuple[str, str]],
        unit: str,
        x: int,
        y: int,
        *,
        width: int = 12,
        description: str | None = None,
        ratio: bool = False,
        log_scale: bool = False,
    ) -> None:
        custom: dict[str, Any] = {
            "drawStyle": "line",
            "fillOpacity": 10,
            "lineWidth": 2,
            "showPoints": "never",
        }
        if log_scale:
            custom["scaleDistribution"] = {"type": "log", "log": 10}
        defaults: dict[str, Any] = {
            "color": {"mode": "palette-classic"},
            "custom": custom,
            "unit": unit,
        }
        if ratio:
            defaults["min"] = 0
            defaults["max"] = 1
        self._add(
            {
                "datasource": DATASOURCE,
                "fieldConfig": {"defaults": defaults, "overrides": []},
                "gridPos": {"h": 8, "w": width, "x": x, "y": y},
                "options": {
                    "legend": {
                        "calcs": ["mean", "max"],
                        "displayMode": "table",
                        "placement": "bottom",
                    },
                    "tooltip": {"mode": "multi", "sort": "desc"},
                },
                "targets": [
                    {"expr": expr, "legendFormat": legend, "refId": chr(ord("A") + i)}
                    for i, (expr, legend) in enumerate(targets)
                ],
                "title": title,
                "type": "timeseries",
            },
            description,
        )


def build() -> dict[str, Any]:
    """The dashboard as Grafana's JSON model."""
    board = Board()
    ttft = "vllm:time_to_first_token_seconds"
    itl = "vllm:inter_token_latency_seconds"
    per_gpu = "{{ hostname }} gpu {{ gpu }}"

    board.row("Serving (vLLM)", 0)
    board.stat("TTFT p50", quantile(0.5, ttft, by_service=False), "s", 0, 1, decimals=3)
    board.stat("TTFT p95", quantile(0.95, ttft, by_service=False), "s", 4, 1, decimals=3)
    board.stat(
        "Requests waiting",
        f"sum(vllm:num_requests_waiting{SERVICE})",
        "short",
        8,
        1,
        thresholds=steps(1, 8),
    )
    board.stat(
        "KV cache usage",
        f"max(vllm:kv_cache_usage_perc{SERVICE})",
        "percentunit",
        12,
        1,
        thresholds=steps(0.8, 0.95),
    )
    board.stat(
        "Output tokens/s",
        f"sum(rate(vllm:generation_tokens_total{SERVICE}[5m]))",
        "short",
        16,
        1,
        decimals=1,
    )
    board.stat(
        "Cost per Mtok (prompt + generation)",
        COST_PER_MTOK,
        "currencyUSD",
        20,
        1,
        decimals=3,
        instant=True,
        description=(
            "Spot price of the GPU nodes running the selected services, divided by "
            "their prompt plus generation tokens over 5 minutes. No data below one "
            "token per second."
        ),
    )
    board.timeseries(
        "Time to first token",
        [
            (quantile(0.5, ttft), "p50 {{ inference_service }}"),
            (quantile(0.95, ttft), "p95 {{ inference_service }}"),
        ],
        "s",
        0,
        5,
    )
    board.timeseries(
        "Inter-token latency",
        [
            (quantile(0.5, itl), "p50 {{ inference_service }}"),
            (quantile(0.95, itl), "p95 {{ inference_service }}"),
        ],
        "s",
        12,
        5,
        description=(
            "From histogram buckets, so coarser than a client-side measurement: "
            "the lowest edges are 10, 25 and 50 ms, and a value under 10 ms is "
            "interpolated inside the first bucket."
        ),
    )
    board.timeseries(
        "Queue depth",
        [
            (
                f"sum by (inference_service) (vllm:num_requests_running{SERVICE})",
                "running {{ inference_service }}",
            ),
            (
                f"sum by (inference_service) (vllm:num_requests_waiting{SERVICE})",
                "waiting {{ inference_service }}",
            ),
        ],
        "short",
        0,
        13,
    )
    board.timeseries(
        "KV cache usage",
        [
            (
                f"max by (inference_service) (vllm:kv_cache_usage_perc{SERVICE})",
                "{{ inference_service }}",
            )
        ],
        "percentunit",
        12,
        13,
        ratio=True,
    )
    board.timeseries(
        "Token throughput",
        [
            (
                f"sum by (inference_service) (rate(vllm:prompt_tokens_total{SERVICE}[5m]))",
                "prompt {{ inference_service }}",
            ),
            (
                f"sum by (inference_service) (rate(vllm:generation_tokens_total{SERVICE}[5m]))",
                "generation {{ inference_service }}",
            ),
        ],
        "short",
        0,
        21,
        description="Tokens per second.",
    )
    board.timeseries(
        "Finished requests by reason",
        [
            (
                "sum by (inference_service, finished_reason) "
                f"(rate(vllm:request_success_total{SERVICE}[5m]))",
                "{{ finished_reason }} {{ inference_service }}",
            )
        ],
        "reqps",
        12,
        21,
        description="The success counter covers every finished request, including abort and error.",
    )

    board.row("GPU (DCGM)", 29)
    board.timeseries(
        "GPU utilisation",
        [("clamp_max(max by (hostname, gpu) (DCGM_FI_DEV_GPU_UTIL_RATIO), 1)", per_gpu)],
        "percentunit",
        0,
        30,
        ratio=True,
        description=(
            "One line per physical GPU. Per-pod series add up per-process use and "
            "can exceed 1, so the value is capped."
        ),
    )
    board.timeseries(
        "GPU memory",
        [
            ("max by (hostname, gpu) (DCGM_FI_DEV_FB_USED_BYTES)", f"used {per_gpu}"),
            ("max by (hostname, gpu) (DCGM_FI_DEV_FB_CAPACITY_BYTES)", f"capacity {per_gpu}"),
        ],
        "bytes",
        12,
        30,
    )
    board.timeseries(
        "GPU temperature",
        [("max by (hostname, gpu) (DCGM_FI_DEV_GPU_TEMP_CELSIUS)", per_gpu)],
        "celsius",
        0,
        38,
    )
    board.timeseries(
        "GPU power draw",
        [("max by (hostname, gpu) (DCGM_FI_DEV_BOARD_POWER_WATTS)", per_gpu)],
        "watt",
        12,
        38,
    )

    board.row("Cost (Karpenter spot price)", 46)
    board.timeseries(
        "GPU nodes, cost per hour",
        [(PRICE_ALL_GPU_NODES, "GPU nodes")],
        "currencyUSD",
        0,
        47,
        width=8,
        description=(
            "Karpenter's price estimate for each running node labelled node-type=gpu, "
            "matched on instance type, capacity type and zone. Node labels are read "
            "from kube-state-metrics only: OpenCost publishes a second kube_node_labels."
        ),
    )
    board.timeseries(
        "g5.xlarge spot price by zone",
        [
            (
                "max by (zone) (karpenter_cloudprovider_instance_type_offering_price_estimate"
                '{capacity_type="spot", instance_type="g5.xlarge"})',
                "{{ zone }}",
            )
        ],
        "currencyUSD",
        8,
        47,
        width=8,
        description=(
            "The size the GPU pool launches. Pass the zone's price to llm_bench.py "
            "as --gpu-hourly-usd."
        ),
    )
    board.timeseries(
        "Cost per million tokens (prompt + generation)",
        [(COST_PER_MTOK, "USD per Mtok")],
        "currencyUSD",
        16,
        47,
        width=8,
        log_scale=True,
        description=(
            "GPU nodes running the selected services only. Log scale: the first "
            "minutes of a run are orders of magnitude above the steady state."
        ),
    )

    board.row("Autoscaling", 55)
    board.timeseries(
        "Predictor replicas",
        [
            (
                'kube_deployment_spec_replicas{namespace="mlops", deployment=~"($isvc)-predictor"}',
                "{{ deployment }} wanted",
            ),
            (
                'kube_deployment_status_replicas_available{namespace="mlops", '
                'deployment=~"($isvc)-predictor"}',
                "{{ deployment }} ready",
            ),
        ],
        "short",
        0,
        56,
        description=(
            "Wanted is what the autoscaler asked for; ready is what serves. The gap "
            "between the two lines is the time a new replica takes to start."
        ),
    )
    board.timeseries(
        "Requests in flight per ready replica",
        [
            (
                f"(sum by (inference_service) (vllm:num_requests_running{SERVICE}) "
                f"+ sum by (inference_service) (vllm:num_requests_waiting{SERVICE})) "
                f"/ count by (inference_service) (vllm:num_requests_running{SERVICE})",
                "{{ inference_service }}",
            ),
            ("vector(24)", "scale-out target"),
        ],
        "short",
        12,
        56,
        description=(
            "Running plus waiting requests over the replicas that serve. The "
            "autoscaler divides by all replicas, ready or not, so while a new one "
            "starts this line sits above the target and the autoscaler is already "
            "satisfied (examples/llm-inference/autoscaling.yaml)."
        ),
    )

    return {
        "annotations": {"list": []},
        "editable": True,
        "graphTooltip": 1,
        "id": None,
        "links": [],
        "panels": board.panels,
        "refresh": "30s",
        "schemaVersion": 38,
        "tags": ["gpu", "nvidia", "dcgm", "vllm", "llm"],
        "templating": {
            "list": [
                {
                    "name": "isvc",
                    "label": "InferenceService",
                    "type": "query",
                    "datasource": DATASOURCE,
                    "query": "label_values(vllm:num_requests_running, inference_service)",
                    "refresh": 2,
                    "includeAll": True,
                    # ".+", not ".*": an empty label must not match, or series
                    # scraped without inference_service count a second time.
                    "allValue": ".+",
                    "multi": True,
                    "current": {"selected": True, "text": "All", "value": "$__all"},
                }
            ]
        },
        "time": {"from": "now-1h", "to": "now"},
        "title": "LLM Serving on GPU",
        "uid": "gpu-monitoring",
        "version": 4,
    }


def render() -> str:
    """The ConfigMap manifest as text."""
    body = json.dumps(build(), indent=2)
    return HEADER + "\n".join("    " + line for line in body.splitlines()) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if the committed file differs from the generated one",
    )
    args = parser.parse_args()
    text = render()
    if args.check:
        if OUTPUT.read_text() != text:
            sys.exit(
                f"{OUTPUT.relative_to(REPO_ROOT)} is out of date; run this script to rewrite it"
            )
        return
    OUTPUT.write_text(text)


if __name__ == "__main__":
    main()
