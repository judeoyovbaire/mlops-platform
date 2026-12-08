"""The staged-weights InferenceService must stay the 1.5B service plus the
verification, and its pins must agree with each other.

It is a second copy of a 150-line pod spec. Without this, a fix to the vLLM
settings, the sidecar or the probes in kserve-vllm.yaml would silently miss
it, and a manifest digest updated in one of its two places would leave a pod
that can never start (or an annotation that lies about what was verified).
"""

import copy
import re
import sys
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "weights"))

import fetch_weights as fw

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_DIR = REPO_ROOT / "examples/llm-inference"
SIGNATURE_POLICY = REPO_ROOT / "infrastructure/kubernetes/governance/image-signature-policy.yaml"

SIGNED_IMAGE = re.compile(
    r"^ghcr\.io/judeoyovbaire/mlops-platform/weights-fetch:[0-9a-f]{7}@sha256:[0-9a-f]{64}$"
)


def services(filename: str) -> dict[str, dict[str, Any]]:
    return {
        d["metadata"]["name"]: d
        for d in yaml.safe_load_all((EXAMPLE_DIR / filename).read_text())
        if d and d["kind"] == "InferenceService"
    }


BASE = services("kserve-vllm.yaml")["llm-qwen-1p5b"]
STAGED = services("kserve-vllm-s3.yaml")["llm-qwen-1p5b-s3"]
PREDICTOR = STAGED["spec"]["predictor"]
INIT = PREDICTOR["initContainers"][0]
VLLM = PREDICTOR["containers"][0]


def args(container: dict[str, Any]) -> dict[str, str]:
    return dict(a.lstrip("-").split("=", 1) for a in container["args"])


def test_it_is_the_base_service_plus_the_listed_differences() -> None:
    base, staged = copy.deepcopy(BASE), copy.deepcopy(STAGED)

    # Identity.
    for doc, name in ((base, "llm-qwen-1p5b"), (staged, "llm-qwen-1p5b-s3")):
        assert doc["metadata"].pop("name") == name
        assert doc["metadata"]["labels"].pop("mlops.io/model-name") == name
        doc["metadata"]["labels"].pop("mlops.io/bench-config")
    # The base is scaled by KEDA (autoscaling.yaml); the copy is not.
    assert base["metadata"]["annotations"].pop("serving.kserve.io/autoscalerClass") == "external"
    staged["metadata"]["annotations"].pop("mlops.io/weights-manifest-sha256")

    b, s = base["spec"]["predictor"], staged["spec"]["predictor"]
    assert s.pop("serviceAccountName") == "vllm-weights"
    assert s.pop("automountServiceAccountToken") is False
    # Bucket credentials go to the init container only.
    app_containers = ",".join(c["name"] for c in s["containers"])
    assert s.pop("annotations") == {"eks.amazonaws.com/skip-containers": app_containers}
    assert [c["name"] for c in s.pop("initContainers")] == ["weights-fetch"]

    # Where the model comes from. The label picks the egress NetworkPolicy:
    # HTTPS to everywhere for the Hub, S3 and STS only for the staged copy.
    assert b["labels"].pop("mlops.io/weights-source") == "hub"
    assert s["labels"].pop("mlops.io/weights-source") == "s3"
    b_args, s_args = b["containers"][0]["args"], s["containers"][0]["args"]
    b_args.remove("--model=Qwen/Qwen2.5-1.5B-Instruct")
    b_args.remove(f"--revision={BASE['metadata']['annotations']['mlops.io/hf-revision']}")
    s_args.remove("--model=/models/qwen25-1.5b")
    s["containers"][0]["env"] = [
        e
        for e in s["containers"][0]["env"]
        if e["name"] not in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "VLLM_NO_USAGE_STATS")
    ]
    s["containers"][0]["volumeMounts"].remove(
        {"name": "weights", "mountPath": "/models", "readOnly": True}
    )
    s["volumes"] = [v for v in s["volumes"] if v["name"] != "weights"]
    for spec in (b, s):
        cache = next(v for v in spec["volumes"] if v["name"] == "hf-cache")
        cache["emptyDir"].pop("sizeLimit")

    assert staged == base


def test_the_revision_is_the_same_one_everywhere() -> None:
    revision = STAGED["metadata"]["annotations"]["mlops.io/hf-revision"]
    assert revision == BASE["metadata"]["annotations"]["mlops.io/hf-revision"]
    assert fw.REVISION_RE.match(revision)
    assert args(INIT)["prefix"] == f"models/qwen25-1.5b/{revision}"


def test_the_manifest_digest_is_the_same_in_both_places_and_well_formed() -> None:
    pinned = STAGED["metadata"]["annotations"]["mlops.io/weights-manifest-sha256"]
    assert args(INIT)["manifest-sha256"] == pinned
    assert fw.sha256_argument(pinned) == pinned


def test_every_init_argument_is_one_the_fetcher_takes() -> None:
    source = (REPO_ROOT / "scripts/weights/fetch_weights.py").read_text()
    assert set(args(INIT)) == {"bucket", "prefix", "manifest-sha256", "dest"}
    for flag in args(INIT):
        assert f'"--{flag}"' in source, flag
    assert "command" not in INIT  # the image's entrypoint is the fetcher


def test_vllm_loads_the_directory_the_fetcher_fills_and_cannot_write_it() -> None:
    dest = args(INIT)["dest"]
    assert args(VLLM)["model"] == dest
    assert "revision" not in args(VLLM)
    mounts = {m["name"]: m for m in VLLM["volumeMounts"]}
    assert dest.startswith(mounts["weights"]["mountPath"] + "/")
    assert mounts["weights"]["readOnly"] is True
    init_mount = next(m for m in INIT["volumeMounts"] if m["name"] == "weights")
    assert init_mount["mountPath"] == mounts["weights"]["mountPath"]
    assert not init_mount.get("readOnly")
    # A subdirectory of the mount: the fetcher empties its destination, and
    # the mount root may hold lost+found on some volume types.
    assert dest != mounts["weights"]["mountPath"]


def test_the_hub_client_is_offline() -> None:
    env = {e["name"]: e.get("value") for e in VLLM["env"]}
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["TRANSFORMERS_OFFLINE"] == "1"


def test_the_fetch_image_is_ours_at_an_immutable_tag_and_signature_checked() -> None:
    assert SIGNED_IMAGE.match(INIT["image"]), INIT["image"]
    references = [
        ref
        for policy in yaml.safe_load_all(SIGNATURE_POLICY.read_text())
        if policy
        for rule in policy["spec"]["rules"]
        for entry in rule.get("verifyImages", [])
        for ref in entry["imageReferences"]
    ]
    assert any(INIT["image"].startswith(ref.rstrip("*")) for ref in references)


def test_the_fetch_container_is_locked_down() -> None:
    ctx = INIT["securityContext"]
    assert ctx["runAsNonRoot"] is True and ctx["runAsUser"] == 1000
    assert ctx["readOnlyRootFilesystem"] is True
    assert ctx["allowPrivilegeEscalation"] is False
    assert ctx["capabilities"] == {"drop": ["ALL"]}
    assert [m["name"] for m in INIT["volumeMounts"]] == ["weights"]


def test_the_service_account_is_the_one_terraform_creates_and_binds() -> None:
    weights_tf = (
        REPO_ROOT / "infrastructure/terraform/modules/aws-platform/weights.tf"
    ).read_text()
    iam_tf = (REPO_ROOT / "infrastructure/terraform/modules/eks/iam.tf").read_text()
    account = PREDICTOR["serviceAccountName"]
    assert f'name      = "{account}"' in weights_tf
    assert f'"{STAGED["metadata"]["namespace"]}:{account}"' in iam_tf


def test_the_bucket_and_prefix_match_terraform_and_the_role() -> None:
    storage_tf = (REPO_ROOT / "infrastructure/terraform/modules/eks/storage.tf").read_text()
    iam_tf = (REPO_ROOT / "infrastructure/terraform/modules/eks/iam.tf").read_text()
    assert (
        '"${var.cluster_name}-model-weights-${data.aws_caller_identity.current.account_id}"'
        in storage_tf
    )
    assert args(INIT)["bucket"] == "mlops-platform-dev-model-weights-ACCOUNT_ID"
    # The role reads only under models/; the prefix must be inside it.
    assert "${aws_s3_bucket.model_weights.arn}/models/*" in iam_tf
    assert args(INIT)["prefix"].startswith("models/")


def test_the_weights_volume_has_room_for_the_model() -> None:
    volume = next(v for v in PREDICTOR["volumes"] if v["name"] == "weights")
    assert volume["emptyDir"]["sizeLimit"] == "10Gi"  # the revision is about 3.1 GB
    cache = next(v for v in PREDICTOR["volumes"] if v["name"] == "hf-cache")
    assert cache["emptyDir"]["sizeLimit"] == "1Gi"  # nothing is downloaded into it


def test_the_fetch_container_does_not_raise_what_the_pod_asks_of_the_node() -> None:
    # A pod's request is the larger of its init containers and the sum of its
    # app containers. The GPU node has 4 vCPU; the fetch must fit under vLLM.
    assert INIT["resources"]["requests"] == {"cpu": "500m", "memory": "256Mi"}
    assert INIT["resources"]["limits"] == {"cpu": "2", "memory": "1Gi"}
