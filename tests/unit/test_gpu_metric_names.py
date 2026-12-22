"""Alerts, dashboards and the remote-write allowlist may only name GPU and
vLLM metrics that the pinned exporters publish.

A rule on a metric that does not exist never fires and a panel on it stays
empty; nothing else in CI notices. dcgm-exporter 4.9 renamed its default
metrics and changed their units, 4.10 renamed the two PCIe throughput
series again, and vLLM dropped
``vllm:gpu_cache_usage_perc`` and ``vllm:time_per_output_token_seconds``, so
both lists below belong to one version each:

* ``DCGM_DEFAULT_METRICS``: the metric rows of
  ``deployment/files/default-counters.csv`` in dcgm-exporter 4.10.0, the list
  the Helm chart ships (the label row ``DCGM_FI_SYSTEM_DRIVER_VERSION`` is not
  a series).
* ``VLLM_GAUGES``, ``VLLM_COUNTERS`` and ``VLLM_HISTOGRAMS``: metrics that
  ``PrometheusStatLogger`` declares in ``vllm/v1/metrics/loggers.py`` at
  v0.32.0. prometheus_client exposes a counter as ``<name>_total`` and a
  histogram as ``<name>_bucket``, ``_sum`` and ``_count``.

``test_lists_match_the_pinned_versions`` goes red when either pin moves:
re-derive the lists from the new version's source, then raise the constants.
Comments count: a stale name in a comment is the first thing copied into the
next rule.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

DCGM_CHART_MINOR = "4.10."
DCGM_PIN_FILE = "infrastructure/terraform/environments/aws/dev/variables.tf"
VLLM_IMAGE_TAG = "v0.32.0"
VLLM_PIN_FILE = "examples/llm-inference/kserve-vllm.yaml"

SCANNED_DIRS = (
    "infrastructure/kubernetes",
    "infrastructure/helm",
    "examples/llm-inference",
)
SCANNED_SUFFIXES = {".yaml", ".yml", ".json"}

DCGM_DEFAULT_METRICS = frozenset(
    {
        "DCGM_FI_DEV_SM_CLOCK_HERTZ",
        "DCGM_FI_DEV_MEMORY_CLOCK_HERTZ",
        "DCGM_FI_DEV_MEMORY_TEMP_CELSIUS",
        "DCGM_FI_DEV_GPU_TEMP_CELSIUS",
        "DCGM_FI_DEV_BOARD_POWER_WATTS",
        "DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL",
        "DCGM_FI_DEV_PCIE_REPLAY_TOTAL",
        "DCGM_FI_DEV_GPU_UTIL_RATIO",
        "DCGM_FI_DEV_MEMORY_UTIL_RATIO",
        "DCGM_FI_DEV_ENC_UTIL_RATIO",
        "DCGM_FI_DEV_DEC_UTIL_RATIO",
        "DCGM_FI_DEV_XID_ERROR",
        "DCGM_FI_DEV_FB_CAPACITY_BYTES",
        "DCGM_FI_DEV_FB_FREE_BYTES",
        "DCGM_FI_DEV_FB_USED_BYTES",
        "DCGM_FI_DEV_FB_RESERVED_BYTES",
        "DCGM_FI_DEV_NVLINK_THROUGHPUT_BYTES_PER_SECOND",
        "DCGM_FI_DEV_VGPU_LICENSE_STATUS",
        "DCGM_FI_DEV_ROW_REMAP_UNCORRECTABLE_TOTAL",
        "DCGM_FI_DEV_ROW_REMAP_CORRECTABLE_TOTAL",
        "DCGM_FI_DEV_ROW_REMAP_FAILED",
        "DCGM_FI_PROF_GR_ENGINE_UTIL_RATIO",
        "DCGM_FI_PROF_TENSOR_UTIL_RATIO",
        "DCGM_FI_PROF_DRAM_UTIL_RATIO",
        "DCGM_FI_PROF_PCIE_TX_BYTES_PER_SECOND",
        "DCGM_FI_PROF_PCIE_RX_BYTES_PER_SECOND",
    }
)

VLLM_GAUGES = frozenset(
    {
        "vllm:num_requests_running",
        "vllm:num_requests_waiting",
        "vllm:num_requests_waiting_by_reason",
        "vllm:kv_cache_usage_perc",
    }
)
VLLM_COUNTERS = frozenset(
    {
        "vllm:prefix_cache_queries",
        "vllm:prefix_cache_hits",
        "vllm:prompt_tokens",
        "vllm:prompt_tokens_cached",
        "vllm:generation_tokens",
        "vllm:request_success",
        "vllm:num_preemptions",
    }
)
VLLM_HISTOGRAMS = frozenset(
    {
        "vllm:time_to_first_token_seconds",
        "vllm:inter_token_latency_seconds",
        "vllm:request_time_per_output_token_seconds",
        "vllm:e2e_request_latency_seconds",
        "vllm:request_queue_time_seconds",
        "vllm:request_inference_time_seconds",
        "vllm:request_prefill_time_seconds",
        "vllm:request_decode_time_seconds",
    }
)
# `_` alone is what the scan sees of an allowlist pattern such as
# `vllm:time_to_first_token_seconds_.*`, which keeps all three sample series.
HISTOGRAM_SUFFIXES = ("_bucket", "_sum", "_count", "_")

DCGM_NAME = re.compile(r"\bDCGM_FI_[A-Z0-9_]+")
VLLM_NAME = re.compile(r"\bvllm:[a-z0-9_]+")
DCGM_PIN = re.compile(r"depName=dcgm-exporter[^\n]*\n\s*default\s*=\s*\"(?P<version>[^\"]+)\"")
VLLM_IMAGE = re.compile(r"image:\s*vllm/vllm-openai:(?P<tag>\S+)")


def _scanned_files(root: Path) -> list[Path]:
    files = [
        path
        for directory in SCANNED_DIRS
        for path in sorted((root / directory).rglob("*"))
        if path.is_file() and path.suffix in SCANNED_SUFFIXES
    ]
    assert files, "no files scanned; SCANNED_DIRS is out of date"
    return files


def _names(pattern: re.Pattern[str], root: Path = REPO_ROOT) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in _scanned_files(root):
        for name in pattern.findall(path.read_text()):
            found.setdefault(name, set()).add(str(path.relative_to(root)))
    return found


def _is_vllm_series(name: str) -> bool:
    """True when `name` is a series a v0.32.0 server exposes, suffix included."""
    if name in VLLM_GAUGES:
        return True
    if name.endswith("_total") and name.removesuffix("_total") in VLLM_COUNTERS:
        return True
    return any(
        name.endswith(suffix) and name.removesuffix(suffix) in VLLM_HISTOGRAMS
        for suffix in HISTOGRAM_SUFFIXES
    )


def test_lists_match_the_pinned_versions() -> None:
    pin = DCGM_PIN.search((REPO_ROOT / DCGM_PIN_FILE).read_text())
    assert pin, f"dcgm-exporter pin not found in {DCGM_PIN_FILE}"
    assert pin.group("version").startswith(DCGM_CHART_MINOR), (
        f"dcgm-exporter chart is {pin.group('version')}; DCGM_DEFAULT_METRICS was read from "
        f"{DCGM_CHART_MINOR}x. Re-derive the list from that version's default-counters.csv."
    )
    tags = set(VLLM_IMAGE.findall((REPO_ROOT / VLLM_PIN_FILE).read_text()))
    assert tags == {VLLM_IMAGE_TAG}, (
        f"vLLM image tags are {sorted(tags)}; the VLLM_* lists were read from {VLLM_IMAGE_TAG}. "
        "Re-derive them from that version's vllm/v1/metrics/loggers.py."
    )


def test_dcgm_metrics_are_exported_by_the_pinned_chart() -> None:
    used = _names(DCGM_NAME)
    assert used, "no DCGM metric found; the scan no longer reaches the GPU rules"
    unknown = {
        name: sorted(paths) for name, paths in used.items() if name not in DCGM_DEFAULT_METRICS
    }
    assert not unknown, (
        "not in dcgm-exporter 4.10.0's default metric list "
        f"(a 4.8 or 4.9 name, or one that needs a custom list): {unknown}"
    )


def test_vllm_metrics_exist_in_the_pinned_image() -> None:
    used = _names(VLLM_NAME)
    assert used, "no vLLM metric found; the scan no longer reaches the vLLM rules"
    unknown = {name: sorted(paths) for name, paths in used.items() if not _is_vllm_series(name)}
    assert not unknown, f"not a series vLLM v0.32.0 exposes (check the suffix too): {unknown}"


@pytest.mark.parametrize(
    "name",
    [
        "vllm:kv_cache_usage_perc",
        "vllm:generation_tokens_total",
        "vllm:request_success_total",
        "vllm:time_to_first_token_seconds_bucket",
        "vllm:inter_token_latency_seconds_",
    ],
)
def test_exposed_series_are_accepted(name: str) -> None:
    assert _is_vllm_series(name)


@pytest.mark.parametrize(
    "name",
    [
        "vllm:gpu_cache_usage_perc",  # renamed to kv_cache_usage_perc
        "vllm:time_per_output_token_seconds_bucket",  # now inter_token_latency_seconds
        "vllm:generation_tokens",  # a counter is exposed with _total
        "vllm:kv_cache_usage_perc_total",  # a gauge has no suffix
        "vllm:time_to_first_token_seconds",  # a histogram has no bare series
    ],
)
def test_missing_series_are_rejected(name: str) -> None:
    assert not _is_vllm_series(name)


def test_scan_reports_a_stale_name(tmp_path: Path) -> None:
    rules = tmp_path / "infrastructure" / "kubernetes"
    rules.mkdir(parents=True)
    (rules / "rules.yaml").write_text("expr: avg(DCGM_FI_DEV_GPU_UTIL) < 20\n")
    used = _names(DCGM_NAME, root=tmp_path)
    assert set(used) == {"DCGM_FI_DEV_GPU_UTIL"}
    assert not set(used) <= DCGM_DEFAULT_METRICS
