"""Every alert rule must have a promtool case that expects it to fire.

An expression that never fires is valid PromQL, and so is an annotation that
names a label the series does not have: InferenceServiceNotReady shipped with
"has only 1 of  replicas available" until a test rendered it. promtool runs
the cases (scripts/test-alert-rules.sh); this only checks that none is
missing, which promtool cannot know.
"""

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]


def alert_names() -> set[str]:
    documents = yaml.safe_load_all((ROOT / "infrastructure/kubernetes/monitoring.yaml").read_text())
    return {
        rule["alert"]
        for document in documents
        if document and document.get("kind") == "PrometheusRule"
        for group in document["spec"]["groups"]
        for rule in group["rules"]
        if "alert" in rule
    }


def cases() -> list[dict[str, Any]]:
    found = []
    for path in sorted((ROOT / "tests/alerts").glob("*_test.yaml")):
        for test in yaml.safe_load(path.read_text())["tests"]:
            found.extend(test.get("alert_rule_test", []))
    return found


def test_every_alert_is_expected_to_fire_in_some_case() -> None:
    fired = {case["alertname"] for case in cases() if case.get("exp_alerts")}
    assert alert_names() - fired == set()


def test_every_alert_is_expected_to_stay_quiet_in_some_case() -> None:
    # A rule that always fires passes every "it fires" case.
    # Not at time 0, where nothing has been evaluated twice and nothing fires.
    quiet = {
        case["alertname"]
        for case in cases()
        if case.get("exp_alerts") == [] and str(case["eval_time"]) not in ("0", "0s", "0m")
    }
    assert alert_names() - quiet == set()


def test_no_case_names_an_alert_that_does_not_exist() -> None:
    # promtool passes "expect nothing" for a name with a typo in it.
    assert {case["alertname"] for case in cases()} - alert_names() == set()
