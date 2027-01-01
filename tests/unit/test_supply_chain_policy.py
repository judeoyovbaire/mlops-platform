"""Keeps the image-signature trust root pinned to this repository.

The Kyverno verifyImages rule cannot run hermetically (it calls Rekor and the
registry), so tests/policies/ cannot exercise it. Before JDH-404 it accepted
`ghcr.io/*/mlops-platform/*` signed by `https://github.com/.*/...`, i.e. any
GitHub account with a repo of the same name. These assertions stop that
regression and keep the cluster policy and the CI verify step in lockstep.
"""

import os
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
REPO = "judeoyovbaire/mlops-platform"
SUBJECT = f"https://github.com/{REPO}/.github/workflows/build-sign-publish.yaml@refs/heads/main"
ISSUER = "https://token.actions.githubusercontent.com"


def _verify_rule() -> dict:
    docs = yaml.safe_load_all(
        (ROOT / "infrastructure/kubernetes/governance/image-signature-policy.yaml").read_text()
    )
    policy = next(d for d in docs if d and d["metadata"]["name"] == "verify-image-signatures")
    assert policy["spec"]["validationFailureAction"] == "Enforce"
    (rule,) = policy["spec"]["rules"]
    (verify,) = rule["verifyImages"]
    return verify


def test_image_references_scoped_to_this_repo() -> None:
    assert _verify_rule()["imageReferences"] == [f"ghcr.io/{REPO}/*"]


def test_keyless_identity_is_exact() -> None:
    (attestor,) = _verify_rule()["attestors"]
    (entry,) = attestor["entries"]
    keyless = entry["keyless"]
    assert keyless["issuer"] == ISSUER
    assert keyless["subject"] == SUBJECT
    assert "subjectRegExp" not in keyless


def test_ci_verifies_the_same_identity_by_digest() -> None:
    workflow = (ROOT / ".github/workflows/build-sign-publish.yaml").read_text()
    assert (
        '--certificate-identity="https://github.com/${{ github.repository }}'
        '/.github/workflows/build-sign-publish.yaml@refs/heads/main"'
    ) in workflow
    assert "--certificate-identity-regexp" not in workflow
    assert ":latest" not in workflow.split("cosign verify", 1)[1].split("\n\n", 1)[0]


ADMISSION_SCRIPT = "./scripts/test-image-admission.sh"


def _steps(workflow: str, job: str) -> list[dict]:
    doc = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
    return doc["jobs"][job]["steps"]


def _index(steps: list[dict], needle: str) -> int:
    (found,) = [
        i
        for i, step in enumerate(steps)
        if needle in f"{step.get('run', '')}{step.get('uses', '')}"
    ]
    return found


def _runs_unconditionally(step: dict) -> None:
    assert "continue-on-error" not in step
    assert "if" not in step


def test_policy_reads_sigstore_bundles() -> None:
    """cosign 3 attaches a bundle and writes no .sig tag; without this type
    Kyverno refuses every image the workflow signs (session 2026-12-31)."""
    assert _verify_rule()["type"] == "SigstoreBundle"


def test_build_checks_the_image_against_the_cluster_policy() -> None:
    """`cosign verify` passing is not the cluster admitting the image. The
    check is a real step of the signing job, by digest, after the signature
    and before the attestations, so the signature alone has to satisfy the
    policy on a first run."""
    steps = _steps("build-sign-publish.yaml", "build-sign-publish")
    sign = _index(steps, "cosign sign --yes")
    check = _index(steps, ADMISSION_SCRIPT)
    provenance = _index(steps, "actions/attest-build-provenance@")
    sbom = _index(steps, "cosign attest --yes")
    assert sign < check < provenance < sbom
    step = steps[check]
    _runs_unconditionally(step)
    assert "@${DIGEST}" in step["run"], "checked by digest, not by a tag"
    assert step["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"


def test_pull_requests_check_the_pinned_images_against_the_policy() -> None:
    """The step exists in the policy job, runs on pull requests, cannot be
    skipped by a failure flag, and covers the files that can break admission:
    the policy, the script and the manifests that pin images."""
    steps = _steps("ci-cd.yaml", "test-policies")
    step = steps[_index(steps, ADMISSION_SCRIPT)]
    assert "continue-on-error" not in step
    assert step["if"] == "github.event_name == 'pull_request'"
    run = step["run"]
    assert run.rstrip().endswith(ADMISSION_SCRIPT)
    for path in (
        "infrastructure/kubernetes/governance/image-signature-policy.yaml",
        "scripts/test-image-admission.sh",
        "examples",
        "infrastructure/kubernetes",
    ):
        assert re.search(rf"(^|\s){re.escape(path)}(\s|$)", run), path


def test_kyverno_cli_pin_is_the_same_in_both_workflows() -> None:
    pin = re.compile(r"depName=kyverno/kyverno\s*\n\s*release:\s*(v[\d.]+)")
    pins = {
        name: pin.findall((ROOT / ".github/workflows" / name).read_text())
        for name in ("ci-cd.yaml", "build-sign-publish.yaml")
    }
    assert pins["ci-cd.yaml"] and pins["build-sign-publish.yaml"], pins
    assert len({v for found in pins.values() for v in found}) == 1, pins


def test_admission_script_has_its_negative_control() -> None:
    """The script must keep both halves: the policy file as written, and the
    copy that trusts another workflow, which has to refuse for the signer."""
    path = ROOT / "scripts/test-image-admission.sh"
    assert os.access(path, os.X_OK), "both workflows call it directly"
    script = path.read_text()
    assert "infrastructure/kubernetes/governance/image-signature-policy.yaml" in script
    assert "--registry" in script
    # The workflow the script swaps out is the one the policy trusts.
    assert "TRUSTED='build-sign-publish\\.yaml@refs/heads/main'" in script
    assert SUBJECT.endswith("build-sign-publish.yaml@refs/heads/main")
    # A refusal counts only with the verifier's message about the signer;
    # the copy must differ from the policy; an admitted negative fails.
    assert "REFUSAL='no matching signatures|subject mismatch'" in script
    assert 'grep -qE "${REFUSAL}"' in script
    assert 'cmp -s "${POLICY}" "${WORK}/other-signer.yaml"' in script
    for verdict in ("NOT CHECKED", "UNCLEAR", "REFUSED"):
        assert verdict in script


def test_admission_script_only_takes_pinned_images_of_this_repository() -> None:
    """Its image pattern needs a tag or a digest and this repository's path."""
    script = (ROOT / "scripts/test-image-admission.sh").read_text()
    values = dict(re.findall(r"^([A-Z_]+)='([^']*)'$", script, flags=re.M))
    pattern = re.compile(
        f"^{values['REPO_PATH']}(:{values['TAG']}(@{values['DIGEST']})?|@{values['DIGEST']})$"
    )
    base = f"ghcr.io/{REPO}/llm-bench"
    digest = "sha256:" + "a" * 64
    for good in (f"{base}:f7be71f", f"{base}@{digest}", f"{base}:1.2.3@{digest}"):
        assert pattern.match(good), good
    for bad in (base, f"{base}:f7be71f.", f"{base}@sha256:abc", "docker.io/library/nginx:1"):
        assert not pattern.match(bad), bad
    assert REPO in values["REPO_PATH"]
