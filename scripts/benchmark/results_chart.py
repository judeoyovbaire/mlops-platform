"""Draw the throughput chart for the committed benchmark results.

Reads examples/llm-inference/results/{bf16,awq,1p5b}.json and writes one SVG:
output tokens per second against concurrency for the 512:256 shape, one line
per model. Standard library only, so the chart can be rebuilt anywhere the
harness runs, and the output is deterministic so a test can compare it with
the committed file.

    uv run python scripts/benchmark/results_chart.py          # rewrite
    uv run python scripts/benchmark/results_chart.py --check  # compare
"""

import argparse
import json
import sys
from itertools import pairwise
from pathlib import Path
from xml.sax.saxutils import escape

REPO_ROOT = Path(__file__).resolve().parents[2]
RESULTS = REPO_ROOT / "examples" / "llm-inference" / "results"
OUTPUT = RESULTS / "throughput-512-256.svg"

INPUT_LEN, OUTPUT_LEN = 512, 256

# File, legend name, colour. The colours are three hues that stay apart for
# colour-blind readers; the names are also written at the line ends, so no
# line is identified by colour alone.
SERIES = [
    ("1p5b.json", "Qwen2.5-1.5B, bf16", "#257de0"),
    ("awq.json", "Qwen2.5-7B, AWQ 4-bit", "#f47230"),
    ("bf16.json", "Qwen2.5-7B, bf16", "#00b894"),
]

# The one point the results README flags: a round stalled on 2026-11-29.
# (Rerun on 2026-12-31 it did not; that run is not on this chart.)
# This, the vLLM version and the sample sizes in the captions describe the
# 2026-11-29 run; a new set of results needs them looked at again.
STALLED = ("bf16.json", 8)

WIDTH, HEIGHT = 760, 460
LEFT, RIGHT, TOP, BOTTOM = 64, 590, 96, 376
X_MAX = 16
Y_MAX, Y_STEP = 1600, 400

TEXT = "#191919"
MUTED = "#666666"
GRID = "#e6e6e6"
SURFACE = "#ffffff"
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"


def load(filename: str) -> list[tuple[int, float]]:
    """(concurrency, output tokens per second) for the charted shape."""
    report = json.loads((RESULTS / filename).read_text(encoding="utf-8"))
    points = [
        (int(level["concurrency"]), float(level["aggregate_tokens_per_s"]))
        for level in report["levels"]
        if level["input_len"] == INPUT_LEN and level["output_len"] == OUTPUT_LEN
    ]
    if not points:
        sys.exit(f"{filename}: no levels for the {INPUT_LEN}:{OUTPUT_LEN} shape")
    return sorted(points)


def x_of(concurrency: float) -> float:
    return LEFT + (RIGHT - LEFT) * concurrency / X_MAX


def y_of(tokens_per_s: float) -> float:
    return BOTTOM - (BOTTOM - TOP) * tokens_per_s / Y_MAX


def text(x: float, y: float, body: str, *, size: int = 12, fill: str = TEXT, **attrs: str) -> str:
    extra = "".join(f' {key.replace("_", "-")}="{value}"' for key, value in attrs.items())
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}"{extra}>{escape(body)}</text>'


def render() -> str:
    data = {filename: load(filename) for filename, _, _ in SERIES}
    top = max(value for points in data.values() for _, value in points)
    if top > Y_MAX:
        sys.exit(f"a point at {top} tokens/s is above the chart's {Y_MAX} axis; raise Y_MAX")
    widest = max(c for points in data.values() for c, _ in points)
    if widest > X_MAX:
        sys.exit(f"concurrency {widest} is beyond the chart's {X_MAX} axis; raise X_MAX")
    if STALLED[1] not in dict(data[STALLED[0]]):
        sys.exit(f"the flagged point {STALLED} is not in the results; update STALLED")

    summary = "; ".join(
        f"{name}: " + ", ".join(f"{value:.0f} at {c}" for c, value in data[filename])
        for filename, name, _ in SERIES
    )
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" '
        f'width="{WIDTH}" height="{HEIGHT}" font-family="{FONT}" role="img" '
        'aria-labelledby="chart-title chart-desc">',
        '<title id="chart-title">Output tokens per second against concurrency, '
        f"{INPUT_LEN} input and {OUTPUT_LEN} output tokens</title>",
        f'<desc id="chart-desc">{escape(summary)}. Output tokens per second at each concurrency.</desc>',
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="{SURFACE}"/>',
        text(LEFT, 30, "Throughput against concurrency on one A10G", size=16, font_weight="600"),
        text(
            LEFT,
            50,
            f"Output tokens per second, {INPUT_LEN} input and {OUTPUT_LEN} output tokens, "
            "vLLM v0.32.0 on a g5.xlarge, 2026-11-29",
            fill=MUTED,
        ),
    ]

    # Legend, in the order of the lines from top to bottom.
    legend_x = float(LEFT)
    for _, name, colour in SERIES:
        out.append(
            f'<line x1="{legend_x:.1f}" y1="72" x2="{legend_x + 18:.1f}" y2="72" '
            f'stroke="{colour}" stroke-width="2"/>'
        )
        out.append(f'<circle cx="{legend_x + 9:.1f}" cy="72" r="4" fill="{colour}"/>')
        out.append(text(legend_x + 24, 76, name))
        legend_x += 24 + 7.0 * len(name) + 20

    # Grid and axes: horizontal lines only, quiet.
    for tick in range(0, Y_MAX + 1, Y_STEP):
        y = y_of(tick)
        out.append(
            f'<line x1="{LEFT}" y1="{y:.1f}" x2="{RIGHT}" y2="{y:.1f}" stroke="{GRID}" stroke-width="1"/>'
        )
        out.append(text(LEFT - 8, y + 4, f"{tick:,}", fill=MUTED, text_anchor="end"))
    for concurrency in sorted({c for points in data.values() for c, _ in points}):
        out.append(
            text(x_of(concurrency), BOTTOM + 20, str(concurrency), fill=MUTED, text_anchor="middle")
        )
    out.append(
        text(
            (LEFT + RIGHT) / 2, BOTTOM + 42, "Concurrent requests", fill=MUTED, text_anchor="middle"
        )
    )

    for filename, name, colour in SERIES:
        points = data[filename]
        # One segment at a time, so the two that touch the stalled point can
        # be dashed: the dip there is not a measured trend.
        for (c0, v0), (c1, v1) in pairwise(points):
            dashed = STALLED in ((filename, c0), (filename, c1))
            dash = ' stroke-dasharray="5 4"' if dashed else ""
            out.append(
                f'<line x1="{x_of(c0):.1f}" y1="{y_of(v0):.1f}" x2="{x_of(c1):.1f}" '
                f'y2="{y_of(v1):.1f}" stroke="{colour}" stroke-width="2" '
                f'stroke-linecap="round"{dash}/>'
            )
        for concurrency, value in points:
            stalled = (filename, concurrency) == STALLED
            fill = SURFACE if stalled else colour
            stroke = colour if stalled else SURFACE
            out.append(
                f'<circle cx="{x_of(concurrency):.1f}" cy="{y_of(value):.1f}" r="4.5" '
                f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
            )
        last_c, last_value = points[-1]
        out.append(text(x_of(last_c) + 12, y_of(last_value) - 2, name, font_weight="600"))
        out.append(
            text(
                x_of(last_c) + 12, y_of(last_value) + 13, f"{last_value:,.0f} tokens/s", fill=MUTED
            )
        )

    stalled_value = dict(data[STALLED[0]])[STALLED[1]]
    note_x, note_y = x_of(STALLED[1]), y_of(stalled_value)
    out.append(
        f'<line x1="{note_x:.1f}" y1="{note_y - 8:.1f}" x2="{note_x:.1f}" y2="{note_y - 13:.1f}" '
        f'stroke="{MUTED}" stroke-width="1"/>'
    )
    out.append(
        text(
            note_x,
            note_y - 18,
            "one round stalled that day",
            size=11,
            fill=MUTED,
            text_anchor="middle",
        )
    )

    out.append(
        text(
            LEFT,
            HEIGHT - 10,
            "Closed loop, requests arrive in bursts, 24 to 48 requests per point. "
            "Method and limits: results/README.md.",
            size=11,
            fill=MUTED,
        )
    )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if the committed file differs from the generated one",
    )
    args = parser.parse_args()
    svg = render()
    if args.check:
        if not OUTPUT.exists() or OUTPUT.read_text(encoding="utf-8") != svg:
            sys.exit(
                f"{OUTPUT.relative_to(REPO_ROOT)} is out of date; run this script to rewrite it"
            )
        return
    OUTPUT.write_text(svg, encoding="utf-8")


if __name__ == "__main__":
    main()
