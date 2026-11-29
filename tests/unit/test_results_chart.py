"""The committed throughput chart must be what its generator draws from the JSON.

The SVG is generated (scripts/benchmark/results_chart.py). A new results file
without a new chart, or a hand edit to the SVG, would leave the picture
disagreeing with the tables next to it.
"""

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "benchmark"))

import results_chart as chart

SVG = "{http://www.w3.org/2000/svg}"


def test_committed_chart_matches_the_generator() -> None:
    assert chart.OUTPUT.read_text() == chart.render(), (
        "throughput-512-256.svg is out of date: run "
        "`uv run python scripts/benchmark/results_chart.py`"
    )


def test_chart_is_valid_svg_with_three_segments_per_model() -> None:
    root = ET.fromstring(chart.render())
    assert root.tag == f"{SVG}svg"
    for _, _, colour in chart.SERIES:
        segments = [
            node
            for node in root.findall(f"{SVG}line")
            if node.attrib["stroke"] == colour and node.attrib["stroke-width"] == "2"
        ]
        # Three between the four points (concurrency 1, 4, 8, 16), one in the legend.
        assert len(segments) == 4, colour


def test_a_known_point_lands_where_the_axes_say() -> None:
    # Literal anchors, so a flipped axis or the wrong JSON field fails here:
    # AWQ at concurrency 16 is 825.9 tokens/s, on a 0 to 1,600 axis.
    assert dict(chart.load("awq.json"))[16] == 825.9
    assert (round(chart.x_of(16), 1), round(chart.y_of(825.9), 1)) == (590.0, 231.5)
    assert (chart.x_of(0), chart.y_of(0)) == (chart.LEFT, chart.BOTTOM)
    assert 'x2="590.0" y2="231.5"' in chart.render()


def test_every_model_is_named_in_the_legend_and_at_its_line_end() -> None:
    labels = [node.text for node in ET.fromstring(chart.render()).iter(f"{SVG}text")]
    for _, name, _ in chart.SERIES:
        assert labels.count(name) == 2, name


def test_end_labels_carry_the_measured_value() -> None:
    labels = [node.text for node in ET.fromstring(chart.render()).iter(f"{SVG}text")]
    for filename, _, _ in chart.SERIES:
        concurrency, value = chart.load(filename)[-1]
        assert concurrency == 16
        assert f"{value:,.0f} tokens/s" in labels


def test_points_sit_inside_the_plot_area() -> None:
    for filename, _, _ in chart.SERIES:
        for concurrency, value in chart.load(filename):
            assert chart.LEFT <= chart.x_of(concurrency) <= chart.RIGHT
            assert chart.TOP <= chart.y_of(value) <= chart.BOTTOM


def test_the_stalled_point_is_hollow_and_its_segments_are_dashed() -> None:
    filename, concurrency = chart.STALLED
    value = dict(chart.load(filename))[concurrency]
    root = ET.fromstring(chart.render())
    hollow = [node for node in root.iter(f"{SVG}circle") if node.attrib["fill"] == chart.SURFACE]
    assert len(hollow) == 1
    x, y = f"{chart.x_of(concurrency):.1f}", f"{chart.y_of(value):.1f}"
    assert (hollow[0].attrib["cx"], hollow[0].attrib["cy"]) == (x, y) == ("327.0", "346.8")
    dashed = [node for node in root.iter(f"{SVG}line") if "stroke-dasharray" in node.attrib]
    assert len(dashed) == 2
    for segment in dashed:
        ends = (
            (segment.attrib["x1"], segment.attrib["y1"]),
            (segment.attrib["x2"], segment.attrib["y2"]),
        )
        assert (x, y) in ends
