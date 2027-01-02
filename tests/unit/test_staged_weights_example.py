"""Each staged-weights InferenceService must stay its Hub-path service plus
the verification, and its pins must agree with each other.

Each is a second copy of a 150-line pod spec. Without this, a fix to the vLLM
settings, the sidecar or the probes in kserve-vllm.yaml would silently miss
it, and a manifest digest updated in one of its two places would leave a pod
that can never start (or an annotation that lies about what was verified).

Three pairs. Only the 1.5B one has run (2026-12-23); these tests hold the two
7B ones to the same shape and show nothing about how they behave.
"""

import copy
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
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


HUB_SERVICES = services("kserve-vllm.yaml")
STAGED_SERVICES = services("kserve-vllm-s3.yaml")


@dataclass(frozen=True)
class Pair:
    """A Hub-path service and its staged copy, with what the copy pins."""

    base_name: str
    repo: str
    served_name: str
    revision: str
    manifest_sha256: str
    volume_size: str

    @property
    def base(self) -> dict[str, Any]:
        return HUB_SERVICES[self.base_name]

    @property
    def staged(self) -> dict[str, Any]:
        return STAGED_SERVICES[f"{self.base_name}-s3"]

    @property
    def predictor(self) -> dict[str, Any]:
        return self.staged["spec"]["predictor"]

    @property
    def init(self) -> dict[str, Any]:
        (container,) = self.predictor["initContainers"]
        return container

    @property
    def vllm(self) -> dict[str, Any]:
        return self.predictor["containers"][0]


# The revisions and digests are written out here, not read from the file, so
# that a pin changed in the manifest alone fails a test. The sizes are the
# Hub's for each revision: about 3.1 GB, 15.24 GB (14.2 GiB) and 5.58 GB
# (5.2 GiB).
PAIRS = [
    Pair(
        base_name="llm-qwen-1p5b",
        repo="Qwen/Qwen2.5-1.5B-Instruct",
        served_name="qwen25-1.5b",
        revision="989aa7980e4cf806f80c7fef2b1adb7bc71aa306",  # pragma: allowlist secret
        manifest_sha256="6a3394dc35284077ba17cf427681b41c51c427195e29f4396221117403142d84",  # pragma: allowlist secret
        volume_size="10Gi",
    ),
    Pair(
        base_name="llm-qwen-bf16",
        repo="Qwen/Qwen2.5-7B-Instruct",
        served_name="qwen25-7b",
        revision="a09a35458c702b33eeacc393d103063234e8bc28",  # pragma: allowlist secret
        manifest_sha256="18c6f0727dcf94264a518f128232de995e88b5f681a0b36f247e64059f90cff7",  # pragma: allowlist secret
        volume_size="20Gi",
    ),
    Pair(
        base_name="llm-qwen-awq",
        repo="Qwen/Qwen2.5-7B-Instruct-AWQ",
        served_name="qwen25-7b-awq",
        revision="b25037543e9394b818fdfca67ab2a00ecc7dd641",  # pragma: allowlist secret
        manifest_sha256="f02081d1324fa804ee5e335bbf2d1e9659d43fd0bd7b73817d2fb751a7cb8817",  # pragma: allowlist secret
        volume_size="10Gi",
    ),
]
every_pair = pytest.mark.parametrize("pair", PAIRS, ids=lambda pair: pair.base_name)


def args(container: dict[str, Any]) -> dict[str, str]:
    return dict(a.lstrip("-").split("=", 1) for a in container["args"])


def test_every_hub_service_has_a_staged_copy_and_nothing_else_is_in_the_file() -> None:
    assert sorted(HUB_SERVICES) == sorted(pair.base_name for pair in PAIRS)
    assert sorted(STAGED_SERVICES) == sorted(f"{pair.base_name}-s3" for pair in PAIRS)


@every_pair
def test_it_is_the_base_service_plus_the_listed_differences(pair: Pair) -> None:
    base, staged = copy.deepcopy(pair.base), copy.deepcopy(pair.staged)

    # Identity.
    for doc, name in ((base, pair.base_name), (staged, f"{pair.base_name}-s3")):
        assert doc["metadata"].pop("name") == name
        assert doc["metadata"]["labels"].pop("mlops.io/model-name") == name
        doc["metadata"]["labels"].pop("mlops.io/bench-config")
    # The 1.5B base is scaled by KEDA (autoscaling.yaml); no copy is, and
    # neither 7B base is.
    scaled = base["metadata"]["annotations"].pop("serving.kserve.io/autoscalerClass", None)
    assert scaled == ("external" if pair.base_name == "llm-qwen-1p5b" else None)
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
    b_args.remove(f"--model={pair.repo}")
    b_args.remove(f"--revision={pair.revision}")
    s_args.remove(f"--model=/models/{pair.served_name}")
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


@every_pair
def test_the_revision_is_the_same_one_everywhere(pair: Pair) -> None:
    revision = pair.staged["metadata"]["annotations"]["mlops.io/hf-revision"]
    assert revision == pair.revision
    assert revision == pair.base["metadata"]["annotations"]["mlops.io/hf-revision"]
    assert args(pair.base["spec"]["predictor"]["containers"][0])["revision"] == revision
    assert fw.REVISION_RE.match(revision)
    assert args(pair.init)["prefix"] == f"models/{pair.served_name}/{revision}"


@every_pair
def test_the_served_name_is_the_base_services_and_names_the_prefix(pair: Pair) -> None:
    # A client, and a bench Job, call the copy by the same model name.
    base_vllm = pair.base["spec"]["predictor"]["containers"][0]
    assert args(base_vllm)["served-model-name"] == pair.served_name
    assert args(pair.vllm)["served-model-name"] == pair.served_name
    assert args(pair.init)["dest"] == f"/models/{pair.served_name}"


def test_no_two_services_share_a_prefix_a_revision_or_a_digest() -> None:
    # A copied block with one pin left unchanged would verify, and serve, the
    # wrong model under another's name.
    for value in ("prefix", "manifest-sha256", "dest"):
        assert len({args(pair.init)[value] for pair in PAIRS}) == len(PAIRS), value
    assert len({pair.revision for pair in PAIRS}) == len(PAIRS)


@every_pair
def test_the_manifest_digest_is_the_same_in_both_places_and_well_formed(pair: Pair) -> None:
    pinned = pair.staged["metadata"]["annotations"]["mlops.io/weights-manifest-sha256"]
    assert pinned == pair.manifest_sha256
    assert args(pair.init)["manifest-sha256"] == pinned
    assert fw.sha256_argument(pinned) == pinned


@every_pair
def test_every_init_argument_is_one_the_fetcher_takes(pair: Pair) -> None:
    source = (REPO_ROOT / "scripts/weights/fetch_weights.py").read_text()
    assert set(args(pair.init)) == {"bucket", "prefix", "manifest-sha256", "dest"}
    for flag in args(pair.init):
        assert f'"--{flag}"' in source, flag
    assert "command" not in pair.init  # the image's entrypoint is the fetcher


@every_pair
def test_vllm_loads_the_directory_the_fetcher_fills_and_cannot_write_it(pair: Pair) -> None:
    dest = args(pair.init)["dest"]
    assert args(pair.vllm)["model"] == dest
    assert "revision" not in args(pair.vllm)
    mounts = {m["name"]: m for m in pair.vllm["volumeMounts"]}
    assert dest.startswith(mounts["weights"]["mountPath"] + "/")
    assert mounts["weights"]["readOnly"] is True
    init_mount = next(m for m in pair.init["volumeMounts"] if m["name"] == "weights")
    assert init_mount["mountPath"] == mounts["weights"]["mountPath"]
    assert not init_mount.get("readOnly")
    # A subdirectory of the mount: the fetcher empties its destination, and
    # the mount root may hold lost+found on some volume types.
    assert dest != mounts["weights"]["mountPath"]


@every_pair
def test_the_hub_client_is_offline(pair: Pair) -> None:
    env = {e["name"]: e.get("value") for e in pair.vllm["env"]}
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["VLLM_NO_USAGE_STATS"] == "1"


def test_the_fetch_image_is_ours_at_an_immutable_tag_and_signature_checked() -> None:
    # One image for all three: the one whose signature was verified at
    # admission on 2026-12-23.
    (image,) = {pair.init["image"] for pair in PAIRS}
    assert SIGNED_IMAGE.match(image), image
    references = [
        ref
        for policy in yaml.safe_load_all(SIGNATURE_POLICY.read_text())
        if policy
        for rule in policy["spec"]["rules"]
        for entry in rule.get("verifyImages", [])
        for ref in entry["imageReferences"]
    ]
    assert any(image.startswith(ref.rstrip("*")) for ref in references)


@every_pair
def test_the_fetch_container_is_locked_down(pair: Pair) -> None:
    # The whole context, so a field that is dropped fails too.
    assert pair.init["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "runAsNonRoot": True,
        "runAsUser": 1000,
        "runAsGroup": 1000,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert [m["name"] for m in pair.init["volumeMounts"]] == ["weights"]
    # Nothing but its arguments steers it: no environment (an endpoint
    # override would point it at another store) and no other field.
    assert set(pair.init) == {
        "name",
        "image",
        "args",
        "resources",
        "securityContext",
        "volumeMounts",
    }


@every_pair
def test_the_service_account_is_the_one_terraform_creates_and_binds(pair: Pair) -> None:
    weights_tf = (
        REPO_ROOT / "infrastructure/terraform/modules/aws-platform/weights.tf"
    ).read_text()
    iam_tf = (REPO_ROOT / "infrastructure/terraform/modules/eks/iam.tf").read_text()
    account = pair.predictor["serviceAccountName"]
    assert f'name      = "{account}"' in weights_tf
    assert f'"{pair.staged["metadata"]["namespace"]}:{account}"' in iam_tf


@every_pair
def test_the_bucket_and_prefix_match_terraform_and_the_role(pair: Pair) -> None:
    storage_tf = (REPO_ROOT / "infrastructure/terraform/modules/eks/storage.tf").read_text()
    iam_tf = (REPO_ROOT / "infrastructure/terraform/modules/eks/iam.tf").read_text()
    assert (
        '"${var.cluster_name}-model-weights-${data.aws_caller_identity.current.account_id}"'
        in storage_tf
    )
    assert args(pair.init)["bucket"] == "mlops-platform-dev-model-weights-ACCOUNT_ID"
    # The role reads only under models/; the prefix must be inside it.
    assert "${aws_s3_bucket.model_weights.arn}/models/*" in iam_tf
    assert args(pair.init)["prefix"].startswith("models/")


@every_pair
def test_the_weights_volume_has_room_for_the_model(pair: Pair) -> None:
    volume = next(v for v in pair.predictor["volumes"] if v["name"] == "weights")
    # On the node's disk: "medium: Memory" would hold the model in RAM.
    assert volume["emptyDir"] == {"sizeLimit": pair.volume_size}
    cache = next(v for v in pair.predictor["volumes"] if v["name"] == "hf-cache")
    assert cache["emptyDir"]["sizeLimit"] == "1Gi"  # nothing is downloaded into it
    # Less of the node's disk than the Hub-path service may take for its cache.
    base_cache = next(
        v for v in pair.base["spec"]["predictor"]["volumes"] if v["name"] == "hf-cache"
    )
    assert base_cache["emptyDir"]["sizeLimit"] == "40Gi"
    assert int(pair.volume_size.removesuffix("Gi")) + 1 < 40


@every_pair
def test_the_fetch_container_does_not_raise_what_the_pod_asks_of_the_node(pair: Pair) -> None:
    # A pod's request is the larger of its init containers and the sum of its
    # app containers. The GPU node has 4 vCPU; the fetch must fit under vLLM.
    assert pair.init["resources"]["requests"] == {"cpu": "500m", "memory": "256Mi"}
    assert pair.init["resources"]["limits"] == {"cpu": "2", "memory": "1Gi"}


def test_the_three_copies_ask_for_more_gpus_than_the_pool_allows_so_the_file_says_so() -> None:
    # Applied whole, the file asks for three GPUs; the pool stops at two.
    karpenter = (
        REPO_ROOT / "infrastructure/terraform/modules/aws-platform/karpenter.tf"
    ).read_text()
    assert 'nvidia.com/gpu: "2"' in karpenter
    gpus = sum(int(pair.vllm["resources"]["limits"]["nvidia.com/gpu"]) for pair in PAIRS)
    assert gpus == 3
    header = (EXAMPLE_DIR / "kserve-vllm-s3.yaml").read_text().split("\n---\n")[0]
    assert "Never apply this file without -l" in header
    # No copy's label is one the README's selectors on kserve-vllm.yaml name.
    hub_values = {d["metadata"]["labels"]["mlops.io/bench-config"] for d in HUB_SERVICES.values()}
    staged_values = {
        d["metadata"]["labels"]["mlops.io/bench-config"] for d in STAGED_SERVICES.values()
    }
    assert staged_values == {f"{value}-s3" for value in hub_values}
