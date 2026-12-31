"""The autoscaling timeline must be what its generator draws from the captures.

The SVG is generated (scripts/benchmark/autoscaling_chart.py) from the
2026-12-23 evidence. A hand edit, or a change to the generator without a new
file, would leave the picture disagreeing with the record it cites. The cost
figures in the findings are recomputed here from the same files for the same
reason.
"""

import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "benchmark"))

import autoscaling_chart as chart

SVG = "{http://www.w3.org/2000/svg}"
# Line breaks folded, so a phrase can be found wherever the prose wraps.
FINDINGS = " ".join((chart.RESULTS / "FINDINGS.md").read_text().split())


def labels() -> list[str]:
    return [node.text or "" for node in ET.fromstring(chart.render()).iter(f"{SVG}text")]


def test_committed_chart_matches_the_generator() -> None:
    assert chart.OUTPUT.read_text() == chart.render(), (
        "autoscaling-timeline.svg is out of date: run "
        "`uv run python scripts/benchmark/autoscaling_chart.py`"
    )


def test_the_three_moments_are_the_ones_in_the_session_record() -> None:
    # Literal anchors from docs/evidence/session-2026-12-23/README.md, so a
    # regex that picks up the wrong line fails here.
    events = chart.rescales()
    assert (chart.clock(events[2]), chart.clock(events[1])) == ("22:01:21", "22:27:30")
    assert chart.clock(chart.second_replica_ready()) == "22:07:39"
    assert chart.duration(chart.second_replica_ready() - events[2]) == "6 min 18 s"
    assert "22:07:39 second replica Ready, 6 min 18 s later" in labels()


def test_requests_in_flight_is_the_reading_times_the_replicas_counted() -> None:
    by_time = {chart.clock(s.t): s for s in chart.samples()}
    # 16 per replica on one; 40 on one just after run 2 started; 24 on two.
    assert by_time["21:56:35"].in_flight == 16
    assert by_time["22:01:38"].in_flight == 40
    assert (by_time["22:02:00"].in_flight, by_time["22:02:00"].counted) == (48, 2)
    # Thousandths: 21500m on two replicas.
    assert by_time["22:03:58"].in_flight == 43


def test_there_is_no_reading_while_the_trigger_pointed_at_a_dead_port() -> None:
    start, end = chart.failure_window()
    assert (chart.clock(start), chart.clock(end)) == ("22:18:13", "22:21:08")
    inside = [s for s in chart.samples() if start + 30 <= s.t <= end]
    # "<unknown>", then the fallback value, which is the target and not a reading.
    assert inside and all(s.in_flight is None for s in inside)
    assert "live reading" in labels()


def test_the_second_replica_is_ready_only_after_the_hpa_counted_it() -> None:
    data = chart.samples()
    first_counted = next(s.t for s in data if s.counted == 2)
    first_ready = next(s.t for s in data if s.ready == 2)
    assert first_counted < first_ready
    # The capture samples every 15 to 20 s, so it sees Ready a little late.
    assert 0 <= first_ready - chart.second_replica_ready() <= 30


def test_every_run_is_named_with_its_clients_and_ttft() -> None:
    text = labels()
    runs = chart.runs()
    assert [run.clients for run in runs] == [16, 48, 48, 16]
    for run in runs:
        assert run.name in text
        assert f"TTFT p95 {run.ttft_p95_s:.2f} s" in text
    assert "16 clients, 7 of 4,000 failed" in text


def test_everything_drawn_sits_inside_the_plot_area() -> None:
    for sample in chart.samples():
        assert chart.LEFT <= chart.x_of(sample.t) <= chart.RIGHT
        if sample.in_flight is not None:
            assert chart.LOAD_TOP <= chart.load_y(sample.in_flight) <= chart.LOAD_BOTTOM
    for run in chart.runs():
        assert chart.LEFT <= chart.x_of(run.start) < chart.x_of(run.end) <= chart.RIGHT


def spot_price(instance_type: str, zone: str) -> float:
    capture = (chart.EVIDENCE / "autoscaling-scale-out.txt").read_text()
    match = re.search(rf"^{re.escape(instance_type)}\t{zone}\t([\d.]+)$", capture, re.MULTILINE)
    assert match, (instance_type, zone)
    return float(match.group(1))


def tokens_per_s(document: str) -> float:
    return float(
        json.loads((chart.RESULTS / document).read_text())["levels"][0]["aggregate_tokens_per_s"]
    )


def test_the_findings_quote_the_cost_of_the_second_replica_as_computed() -> None:
    first = spot_price("g5.xlarge", "eu-west-1c")
    second = spot_price("g5.2xlarge", "eu-west-1b")
    # The run documents price the first node only.
    document = json.loads((chart.RESULTS / "autoscaling-two-replicas.json").read_text())
    assert document["gpu_hourly_usd"] == first

    def per_mtok(hourly: float, name: str) -> str:
        return f"{hourly / (tokens_per_s(name) * 3600) * 1e6:.3f}"

    one = per_mtok(first, "autoscaling-below-target.json")
    two = per_mtok(first + second, "autoscaling-two-replicas.json")
    two_small = per_mtok(
        first + spot_price("g5.xlarge", "eu-west-1b"), "autoscaling-two-replicas.json"
    )
    assert (one, two, two_small) == ("0.121", "0.117", "0.101")
    for figure in (one, two, two_small, f"{first:.2f}", f"{first + second:.2f}"):
        assert figure in FINDINGS, figure

    # The second node, from its launch to its termination (final-state.txt).
    state = (chart.EVIDENCE / "final-state.txt").read_text()
    match = re.search(
        r"g5\.2xlarge\teu-west-1b\tterminated\t\S+T(\d\d:\d\d:\d\d)\+00:00\t"
        r"User initiated \(\S+ (\d\d:\d\d:\d\d) GMT\)",
        state,
    )
    assert match
    lifetime = chart.seconds(match.group(2)) - chart.seconds(match.group(1))
    assert chart.duration(lifetime) == "27 min 58 s"
    assert f"{second * lifetime / 3600:.2f}" == "0.44"
    serving = chart.rescales()[1] - chart.second_replica_ready()
    assert chart.duration(serving) == "19 min 51 s"
    for figure in ("27 min 58 s", "0.44 USD", "19 min 51 s"):
        assert figure in FINDINGS, figure
    assert f"{(lifetime - serving) / lifetime:.0%}" == "29%"
    assert "**29 % of what the second node cost bought no serving.**" in FINDINGS

    # The comparison is at unequal load, and the findings must say so.
    one_tps = tokens_per_s("autoscaling-below-target.json")
    two_tps = tokens_per_s("autoscaling-two-replicas.json")
    assert (f"{(first + second) / first:.1f}", f"{two_tps / one_tps:.1f}") == ("2.4", "2.5")
    assert "2.4 times one" in FINDINGS
    assert "2.5 times the tokens" in FINDINGS
    assert "24 clients per replica against 16" in FINDINGS
    at_equal_load = f"{(first + second) / (2 * one_tps * 3600) * 1e6:.3f}"
    assert at_equal_load == "0.148"
    assert f"about {at_equal_load} USD" in FINDINGS

    def attainment(name: str) -> float:
        level = json.loads((chart.RESULTS / name).read_text())["levels"][0]
        return float(level["slo_attainment"])

    assert f"{attainment('autoscaling-scale-out.json'):.0%}" == "85%"
    assert f"{attainment('autoscaling-two-replicas.json'):.1%}" == "99.9%"
    assert "85 % of requests inside the latency target" in FINDINGS
    assert "99.9 % once both served" in FINDINGS
