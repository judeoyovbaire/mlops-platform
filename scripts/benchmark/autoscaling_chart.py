"""Draw the timeline of the 2026-12-23 autoscaling runs.

Reads the captures of that session (docs/evidence/session-2026-12-23) and the
four run documents (examples/llm-inference/results/autoscaling-*.json) and
writes one SVG: requests in flight against the target, and the replicas the
HPA counted against replicas Ready, on one time axis. Standard library only, and the
output is deterministic so a test can compare it with the committed file.

    uv run python scripts/benchmark/autoscaling_chart.py          # rewrite
    uv run python scripts/benchmark/autoscaling_chart.py --check  # compare

What is drawn is what was captured: the HPA's reading every 15 to 20 s, not
the Prometheus series. Time to first token was not sampled over time, so it
appears as one figure per run, from the harness.
"""

import argparse
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

REPO_ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = REPO_ROOT / "docs" / "evidence" / "session-2026-12-23"
RESULTS = REPO_ROOT / "examples" / "llm-inference" / "results"
OUTPUT = RESULTS / "autoscaling-timeline.svg"

# Run label, the Job's log in the evidence, the run document.
RUNS = [
    ("Run 1", "llm-bench-below-target.txt", "autoscaling-below-target.json"),
    ("Run 2", "llm-bench-scale-out.txt", "autoscaling-scale-out.json"),
    ("Run 3", "llm-bench-two-replicas.txt", "autoscaling-two-replicas.json"),
    ("Run 4", "llm-bench-scale-in.txt", "autoscaling-scale-in.json"),
]
TARGET_PER_REPLICA = 24

WIDTH, HEIGHT = 920, 560
LEFT, RIGHT = 64, 890
LOAD_TOP, LOAD_BOTTOM = 150, 330
REPLICA_TOP, REPLICA_BOTTOM = 400, 460
T_START, T_END = 21 * 3600 + 55 * 60, 22 * 3600 + 36 * 60
LOAD_MAX, LOAD_STEP = 72, 24
REPLICA_MAX = 2

TEXT = "#191919"
MUTED = "#666666"
GRID = "#e6e6e6"
BAND = "#f4f5f6"
SURFACE = "#ffffff"
LOAD_COLOUR = "#257de0"
COUNTED_COLOUR = "#f47230"
READY_COLOUR = "#00b894"
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"

SAMPLE = re.compile(
    r"^(\d\d):(\d\d):(\d\d) hpa\[targets=(\S+)/24 \(avg\) \S+ min=\S+ max=(\d+) replicas=\S+\] "
    r"so_ready=\S+ active=\S+ fallback=(\S+) pods\[(.*?)\]"
)


@dataclass(frozen=True)
class Sample:
    t: int
    in_flight: float | None
    counted: int
    ready: int


@dataclass(frozen=True)
class Run:
    name: str
    start: int
    end: int
    clients: int
    requests: int
    errors: int
    ttft_p95_s: float


def seconds(clock: str) -> int:
    hours, minutes, secs = (int(part) for part in clock.split(":"))
    return hours * 3600 + minutes * 60 + secs


def clock(t: int) -> str:
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def quantity(text: str) -> float | None:
    """The HPA's reading: "16", "21500m" (thousandths) or "<unknown>"."""
    if text.endswith("m"):
        return int(text[:-1]) / 1000
    return float(text) if text.isdigit() else None


def samples() -> list[Sample]:
    found = []
    for line in (EVIDENCE / "autoscaling-timeline.txt").read_text(encoding="utf-8").splitlines():
        match = SAMPLE.match(line)
        if not match:
            continue
        hours, minutes, secs, reading, counted, fallback, pods = match.groups()
        average = quantity(reading)
        # In fallback the HPA is handed the target itself: not a reading.
        if fallback == "True":
            average = None
        ready = 0
        for pod in pods.split():
            _, containers, status = pod.split(":")
            up, total = containers.split("/")
            ready += status == "Running" and up == total
        found.append(
            Sample(
                t=int(hours) * 3600 + int(minutes) * 60 + int(secs),
                # The reading is the average over the replicas the HPA counts
                # (kubectl's REPLICAS column), which follow a decision by up
                # to 40 s: the new pod was already Pending at 22:01:38 while
                # the column still said 1.
                in_flight=None if average is None else average * int(counted),
                counted=int(counted),
                ready=ready,
            )
        )
    if len(found) < 100:
        sys.exit(f"only {len(found)} samples parsed from autoscaling-timeline.txt")
    return [s for s in found if T_START <= s.t <= T_END]


def runs() -> list[Run]:
    found = []
    for name, log, document in RUNS:
        text_ = (EVIDENCE / log).read_text(encoding="utf-8")
        start = re.search(r"T(\d\d:\d\d:\d\d)\.\d+Z concurrency=(\d+):", text_)
        end = re.search(r"T(\d\d:\d\d:\d\d)\.\d+Z \{\"requests\"", text_)
        if not start or not end:
            sys.exit(f"{log}: no start or end line for the run")
        level = json.loads((RESULTS / document).read_text(encoding="utf-8"))["levels"][0]
        if int(start.group(2)) != level["concurrency"]:
            sys.exit(f"{log} and {document} disagree on the number of clients")
        found.append(
            Run(
                name=name,
                start=seconds(start.group(1)),
                end=seconds(end.group(1)),
                clients=int(level["concurrency"]),
                requests=int(level["requests"]),
                errors=int(level["errors"]),
                ttft_p95_s=float(level["ttft_p95_s"]),
            )
        )
    return found


def rescales() -> dict[int, int]:
    """New replica count to the time the HPA decided it."""
    text_ = (EVIDENCE / "autoscaling-scale-in.txt").read_text(encoding="utf-8")
    found = {
        int(size): seconds(when)
        for when, size in re.findall(r"T(\d\d:\d\d:\d\d)Z SuccessfulRescale New size: (\d)", text_)
    }
    if set(found) != {1, 2}:
        sys.exit(f"expected one scale-out and one scale-in event, found {found}")
    return found


def second_replica_ready() -> int:
    text_ = (EVIDENCE / "autoscaling-scale-out.txt").read_text(encoding="utf-8")
    match = re.search(r"predictor-\S+-ht7mn node=.*? Ready=\S+T(\d\d:\d\d:\d\d)Z", text_)
    if not match:
        sys.exit("autoscaling-scale-out.txt: no Ready time for the second replica")
    return seconds(match.group(1))


def failure_window() -> tuple[int, int]:
    text_ = (EVIDENCE / "autoscaling-failure-path.txt").read_text(encoding="utf-8")
    start = re.search(r"--- patch trigger to dead port (\d\d:\d\d:\d\d)", text_)
    end = re.search(r"--- put it back (\d\d:\d\d:\d\d)", text_)
    if not start or not end:
        sys.exit("autoscaling-failure-path.txt: no start or end of the failure path")
    return seconds(start.group(1)), seconds(end.group(1))


def x_of(t: float) -> float:
    return LEFT + (RIGHT - LEFT) * (t - T_START) / (T_END - T_START)


def load_y(value: float) -> float:
    return LOAD_BOTTOM - (LOAD_BOTTOM - LOAD_TOP) * value / LOAD_MAX


def replica_y(value: float) -> float:
    return REPLICA_BOTTOM - (REPLICA_BOTTOM - REPLICA_TOP) * value / REPLICA_MAX


def text(x: float, y: float, body: str, *, size: int = 12, fill: str = TEXT, **attrs: str) -> str:
    extra = "".join(f' {key.replace("_", "-")}="{value}"' for key, value in attrs.items())
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}"{extra}>{escape(body)}</text>'


def line(x1: float, y1: float, x2: float, y2: float, stroke: str, **attrs: str) -> str:
    extra = "".join(f' {key.replace("_", "-")}="{value}"' for key, value in attrs.items())
    return (
        f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{stroke}"{extra}/>'
    )


def step_path(points: list[tuple[int, float]], y_of: Callable[[float], float]) -> str:
    """A value holds from its sample to the next one."""
    parts = [f"M{x_of(points[0][0]):.1f} {y_of(points[0][1]):.1f}"]
    for (_, previous), (t, value) in zip(points, points[1:], strict=False):
        parts.append(f"L{x_of(t):.1f} {y_of(previous):.1f}")
        if value != previous:
            parts.append(f"L{x_of(t):.1f} {y_of(value):.1f}")
    return " ".join(parts)


def duration(secs: int) -> str:
    return f"{secs // 60} min {secs % 60:02d} s"


def render() -> str:
    data, bench, events = samples(), runs(), rescales()
    ready_at, (fail_start, fail_end) = second_replica_ready(), failure_window()
    peak = max(s.in_flight for s in data if s.in_flight is not None)
    if peak > LOAD_MAX:
        sys.exit(f"{peak} requests in flight is above the chart's {LOAD_MAX} axis; raise LOAD_MAX")
    if max(s.counted for s in data) > REPLICA_MAX:
        sys.exit("more replicas than the chart's axis; raise REPLICA_MAX")
    for run in bench:
        if not T_START <= run.start < run.end <= T_END:
            sys.exit(f"{run.name} is outside the chart's time axis")

    wait = ready_at - events[2]
    summary = (
        f"Scale-out decided at {clock(events[2])}, second replica Ready at {clock(ready_at)} "
        f"({duration(wait)} later), scale-in decided at {clock(events[1])}. "
        + " ".join(
            f"{run.name}: {run.clients} clients from {clock(run.start)} to {clock(run.end)}, "
            f"TTFT p95 {run.ttft_p95_s:g} s, {run.errors} of {run.requests} failed."
            for run in bench
        )
    )
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" '
        f'width="{WIDTH}" height="{HEIGHT}" font-family="{FONT}" role="img" '
        'aria-labelledby="chart-title chart-desc">',
        '<title id="chart-title">Autoscaling of llm-qwen-1p5b on 2026-12-23: requests in '
        "flight, and replicas counted by the HPA and Ready, over time</title>",
        f'<desc id="chart-desc">{escape(summary)}</desc>',
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="{SURFACE}"/>',
        text(
            LEFT,
            30,
            "One scale-out and one scale-in, as the HPA saw them",
            size=16,
            font_weight="600",
        ),
        text(
            LEFT,
            50,
            "llm-qwen-1p5b on A10G spot nodes, 2026-12-23, times in UTC. "
            "One HPA reading about every 20 s.",
            fill=MUTED,
        ),
    ]

    # The four runs: a band through both panels, named above the first.
    for run in bench:
        x0, x1 = x_of(run.start), x_of(run.end)
        out.append(
            f'<rect x="{x0:.1f}" y="{LOAD_TOP}" width="{x1 - x0:.1f}" '
            f'height="{REPLICA_BOTTOM - LOAD_TOP}" fill="{BAND}"/>'
        )
        failed = f", {run.errors} of {run.requests:,} failed" if run.errors else ""
        out.append(text(x0 + 2, 86, run.name, font_weight="600"))
        out.append(text(x0 + 2, 102, f"{run.clients} clients{failed}", size=11, fill=MUTED))
        out.append(text(x0 + 2, 117, f"TTFT p95 {run.ttft_p95_s:.2f} s", size=11, fill=MUTED))

    # Panel 1: requests in flight.
    out.append(text(LEFT, LOAD_TOP - 10, "Requests in flight, all replicas", font_weight="600"))
    for tick in range(0, LOAD_MAX + 1, LOAD_STEP):
        y = load_y(tick)
        out.append(line(LEFT, y, RIGHT, y, GRID, stroke_width="1"))
        out.append(text(LEFT - 8, y + 4, str(tick), fill=MUTED, text_anchor="end"))

    # What the ScaledObject aims for: 24 per replica the HPA counts.
    target = [(data[0].t, float(TARGET_PER_REPLICA * data[0].counted))]
    target += [(s.t, float(TARGET_PER_REPLICA * s.counted)) for s in data[1:]]
    target.append((T_END, target[-1][1]))
    out.append(
        f'<path d="{step_path(target, load_y)}" fill="none" stroke="{MUTED}" '
        'stroke-width="1.5" stroke-dasharray="5 4"/>'
    )
    out.append(
        text(
            RIGHT - 4,
            load_y(TARGET_PER_REPLICA) - 6,
            f"target: {TARGET_PER_REPLICA} per replica",
            size=11,
            fill=MUTED,
            text_anchor="end",
        )
    )

    # The reading, broken where the HPA had none.
    segment: list[tuple[int, float]] = []
    segments = []
    for sample in data:
        if sample.in_flight is None:
            if segment:
                segments.append(segment)
            segment = []
        else:
            segment.append((sample.t, sample.in_flight))
    if segment:
        segments.append(segment)
    for points in segments:
        path = " ".join(
            f"{'M' if i == 0 else 'L'}{x_of(t):.1f} {load_y(value):.1f}"
            for i, (t, value) in enumerate(points)
        )
        out.append(
            f'<path d="{path}" fill="none" stroke="{LOAD_COLOUR}" stroke-width="2" '
            'stroke-linejoin="round" stroke-linecap="round"/>'
        )
    x0, x1 = x_of(fail_start), x_of(fail_end)
    out.append(
        f'<rect x="{x0:.1f}" y="{LOAD_TOP}" width="{x1 - x0:.1f}" '
        f'height="{LOAD_BOTTOM - LOAD_TOP}" fill="none" stroke="{MUTED}" '
        'stroke-width="1" stroke-dasharray="2 3"/>'
    )
    out.append(
        text((x0 + x1) / 2, LOAD_TOP + 16, "dead-port", size=10, fill=MUTED, text_anchor="middle")
    )
    out.append(
        text((x0 + x1) / 2, LOAD_TOP + 30, "test: no", size=10, fill=MUTED, text_anchor="middle")
    )
    out.append(
        text(
            (x0 + x1) / 2, LOAD_TOP + 44, "live reading", size=10, fill=MUTED, text_anchor="middle"
        )
    )

    # The three moments, through both panels, named between them.
    # The first and last are written to the left of their line, where there
    # is room; the middle one to the right.
    moments = [
        (events[2], f"scale-out decided {clock(events[2])}", "end"),
        (ready_at, f"{clock(ready_at)} second replica Ready, {duration(wait)} later", "start"),
        (events[1], f"scale-in decided {clock(events[1])}", "end"),
    ]
    for t, label, anchor in moments:
        x = x_of(t)
        out.append(line(x, LOAD_TOP, x, REPLICA_BOTTOM, TEXT, stroke_width="1"))
        offset = 5 if anchor == "start" else -5
        out.append(text(x + offset, 352, label, size=11, text_anchor=anchor))

    # Panel 2: replicas.
    out.append(text(LEFT, REPLICA_TOP - 10, "Replicas", font_weight="600"))
    # To the right of the second moment's line, clear of all three.
    legend_x = x_of(ready_at) + 16
    for name, colour, dash in (
        ("counted by the HPA", COUNTED_COLOUR, ""),
        ("Ready", READY_COLOUR, ' stroke-dasharray="2 3"'),
    ):
        out.append(
            f'<line x1="{legend_x:.1f}" y1="{REPLICA_TOP - 14}" x2="{legend_x + 18:.1f}" '
            f'y2="{REPLICA_TOP - 14}" stroke="{colour}" stroke-width="2"{dash}/>'
        )
        out.append(text(legend_x + 24, REPLICA_TOP - 10, name, size=11, fill=MUTED))
        legend_x += 24 + 6.2 * len(name) + 18
    for tick in range(REPLICA_MAX + 1):
        y = replica_y(tick)
        out.append(line(LEFT, y, RIGHT, y, GRID, stroke_width="1"))
        out.append(text(LEFT - 8, y + 4, str(tick), fill=MUTED, text_anchor="end"))
    ready = [(s.t, float(s.ready)) for s in data] + [(T_END, float(data[-1].ready))]
    counted = [(s.t, float(s.counted)) for s in data] + [(T_END, float(data[-1].counted))]
    # Ready is drawn 3 px lower so the two lines stay apart where they agree.
    out.append(
        f'<path d="{step_path(ready, replica_y)}" transform="translate(0 3)" fill="none" '
        f'stroke="{READY_COLOUR}" stroke-width="2" stroke-dasharray="2 3"/>'
    )
    out.append(
        f'<path d="{step_path(counted, replica_y)}" fill="none" stroke="{COUNTED_COLOUR}" stroke-width="2"/>'
    )

    for t in range(T_START, T_END + 1, 300):
        x = x_of(t)
        out.append(line(x, REPLICA_BOTTOM, x, REPLICA_BOTTOM + 5, MUTED, stroke_width="1"))
        out.append(text(x, REPLICA_BOTTOM + 20, clock(t)[:5], fill=MUTED, text_anchor="middle"))

    out.append(
        text(
            LEFT,
            HEIGHT - 44,
            "Requests in flight is the HPA's reading (an average per replica) times the replicas "
            "it counted, which follow a decision by up to 40 s. Not the Prometheus series.",
            size=11,
            fill=MUTED,
        )
    )
    out.append(
        text(
            LEFT,
            HEIGHT - 28,
            "TTFT was not sampled over time: one p95 per run, from the harness. "
            "Run 2's covers both sides of the scale-out.",
            size=11,
            fill=MUTED,
        )
    )
    out.append(
        text(
            LEFT,
            HEIGHT - 12,
            "Sources: docs/evidence/session-2026-12-23/autoscaling-*.txt and llm-bench-*.txt, "
            "results/autoscaling-*.json.",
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
