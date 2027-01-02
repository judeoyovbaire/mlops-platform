"""Section 6 of the findings page against the sessions' cost captures.

The 2026-11-29 figures are in that session's README only (there is no
capture file), so they are checked against the README's own table.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = REPO_ROOT / "docs/evidence"
FINDINGS = " ".join((REPO_ROOT / "examples/llm-inference/results/FINDINGS.md").read_text().split())


def _capture(session: str) -> dict[str, tuple[float, float]]:
    rows = {}
    for line in (EVIDENCE / session / "cost-by-usage-type.txt").read_text().splitlines():
        if line.startswith("#"):
            continue
        usage, usd, quantity, _unit = line.split("\t")
        rows[usage] = (float(usd), float(quantity))
    return rows


def _row(session: str) -> str:
    rows = _capture(session)
    total = sum(usd for usd, _ in rows.values())
    gpu = sum(usd for usage, (usd, _) in rows.items() if "SpotUsage:g5" in usage)
    nat_usd, nat_gb = rows["EU-NatGateway-Bytes"]
    regional = rows["EU-DataTransfer-Regional-Bytes"][0]
    return f"| {total:.2f} USD | {gpu:.2f} USD | {nat_usd:.2f} USD, {nat_gb:.1f} GB | {regional:.2f} USD |"


def test_the_table_rows_are_the_captures_rounded() -> None:
    for session in ("session-2026-12-23", "session-2026-12-31"):
        assert _row(session) in FINDINGS, (session, _row(session))


def test_the_2026_11_29_row_is_that_records_table() -> None:
    record = (EVIDENCE / "session-2026-11-29/README.md").read_text()
    for figure in (
        "**5.74\nUSD**",
        "| NAT gateway, data processed | 3.28 | 68.2 GB |",
        "| GPU nodes (spot) | 0.87 |",
        "| Regional data transfer (between zones) | 0.77 |",
    ):
        assert figure in record, figure
    assert "| 5.74 USD | 0.87 USD | 3.28 USD, 68.2 GB | 0.77 USD |" in FINDINGS


def test_nat_data_is_larger_than_the_gpu_nodes_in_each_session() -> None:
    assert "larger than the GPU nodes in all three" in FINDINGS
    for session in ("session-2026-12-23", "session-2026-12-31"):
        rows = _capture(session)
        gpu = sum(usd for usage, (usd, _) in rows.items() if "SpotUsage:g5" in usage)
        assert rows["EU-NatGateway-Bytes"][0] > gpu, session


def test_the_rate_and_the_stretches_are_the_2026_12_31_captures() -> None:
    rows = _capture("session-2026-12-31")
    nat_usd, nat_gb = rows["EU-NatGateway-Bytes"]
    assert f"{nat_usd / nat_gb:.3f} USD for each GiB" in FINDINGS
    gpu_usd, gpu_hours = rows["EU-SpotUsage:g5.xlarge"]
    assert f"{gpu_usd / gpu_hours:.3f} USD billed per hour" in FINDINGS

    counts = {}
    path = EVIDENCE / "session-2026-12-31/nat-gateway-bytes.txt"
    for line in path.read_text().splitlines():
        if not line.startswith("#"):
            start, came_in, _out = line.split("\t")
            counts[start[11:16]] = float(came_in)

    def stretch(*starts: str) -> float:
        return sum(counts[s] for s in starts) / 1e9

    deploy = stretch("18:30")
    two_7b = stretch("18:35", "18:40", "18:45")
    weights_only = stretch("19:25")
    scale_out = stretch("19:50", "19:55", "20:00")
    total = sum(counts.values()) / 1e9
    assert f"({total * 1e9 / 2**30:.2f} GiB, against {nat_gb:.2f} billed)" in FINDINGS
    for figure in (
        f"{total:.2f} GB came in",
        f"({deploy:.2f} GB)",
        f"({two_7b:.2f} GB, the first two minutes",
        f"({weights_only:.2f} GB)",
        f"({scale_out:.2f} GB)",
        f"all but {total - deploy - two_7b - weights_only - scale_out:.2f} GB",
    ):
        assert figure in FINDINGS, figure
    node = scale_out - weights_only
    gib = node * 1e9 / 2**30
    assert f"{node:.2f} GB, {gib:.2f} GiB" in FINDINGS
    assert f"about {gib * nat_usd / nat_gb:.2f} USD in data" in FINDINGS
