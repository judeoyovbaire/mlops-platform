"""The Kyverno alerts split failures by what happened (JDH-434).

What the expressions do over time is tested with promtool in tests/alerts;
these tests hold the selectors and the routing to that split.
"""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
SELECTOR = re.compile(r"kyverno_policy_results_total\{([^}]*)\}")
REFUSED = (
    'rule_result=~"fail|error", policy_validation_mode="enforce", '
    'rule_execution_cause="admission_request"'
)
EXISTING = (
    'rule_result=~"fail|error", policy_validation_mode="enforce", '
    'rule_execution_cause="background_scan"'
)
AUDIT = 'rule_result="fail", policy_validation_mode="audit"'
EXPECTED = {
    "KyvernoPolicyViolations": (REFUSED, "warning"),
    "KyvernoExistingViolations": (EXISTING, "info"),
    "KyvernoAuditFindings": (AUDIT, "info"),
}


def alerts() -> dict[str, dict[str, Any]]:
    documents = yaml.safe_load_all((ROOT / "infrastructure/kubernetes/monitoring.yaml").read_text())
    found: dict[str, dict[str, Any]] = {}
    for document in documents:
        if document and document.get("kind") == "PrometheusRule":
            for group in document["spec"]["groups"]:
                for rule in group["rules"]:
                    if "alert" in rule:
                        found[rule["alert"]] = rule
    return found


def test_every_kyverno_alert_is_one_of_the_three() -> None:
    kyverno = {name for name, rule in alerts().items() if "kyverno_policy_results" in rule["expr"]}
    assert kyverno == set(EXPECTED)


def test_every_selector_of_an_alert_is_the_same_and_the_expected_one() -> None:
    # A selector that lost its mode or cause would let one alert count
    # another's failures.
    for name, (selector, _) in EXPECTED.items():
        expr = alerts()[name]["expr"]
        found = SELECTOR.findall(expr)
        assert len(found) == expr.count("kyverno_policy_results_total") == 3
        assert set(found) == {selector}


def test_only_a_refused_request_is_routed() -> None:
    # Alertmanager routes warning and critical; info goes to the null receiver.
    for name, (_, severity) in EXPECTED.items():
        assert alerts()[name]["labels"]["severity"] == severity


def test_a_refusal_alerts_without_delay() -> None:
    assert "for" not in alerts()["KyvernoPolicyViolations"]


def test_the_alert_tests_cover_all_three() -> None:
    tests = (ROOT / "tests/alerts/kyverno_test.yaml").read_text()
    for name in EXPECTED:
        assert f"alertname: {name}" in tests
