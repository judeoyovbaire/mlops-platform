"""scripts/copy-session-image.sh and the deploy workflow steps that use it (ADR-023).

Written and not run: no image has been copied to ECR and no session has
pulled from it. These tests run the script against stubs of ``skopeo`` and
``aws`` on PATH (``jq`` is the real one), so they show which calls the script
makes, in which order, and how it exits. They do not show that skopeo, Docker
Hub or ECR behave as the stubs do. The stubs record every call, so the tests
can also show what was not asked for.

The workflow tests hold the input, the preflight and the copy step in place,
and the repository URL the step builds to the name Terraform gives it. The
preflight's script is also run, against the same stub ``aws``.

The stubs are written once for the module: the first run of a new executable
is slow on macOS, and that, not the script, was most of this file's time.
Every case runs under the shebang's shell; a few run under a second bash
when the machine has a different one.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "copy-session-image.sh"
EXAMPLES = REPO_ROOT / "examples/llm-inference"
WORKFLOW = REPO_ROOT / ".github/workflows/ci-cd.yaml"
STORAGE = REPO_ROOT / "infrastructure/terraform/modules/eks/storage.tf"
DEV = REPO_ROOT / "infrastructure/terraform/environments/aws/dev"
RUNBOOK = REPO_ROOT / "docs/runbooks/burst-session.md"
# The account id AWS documentation uses as a placeholder; it is no one's.
PLACEHOLDER_ACCOUNT = "123456789012"
REGISTRY = f"{PLACEHOLDER_ACCOUNT}.dkr.ecr.eu-west-1.amazonaws.com"
REPO_PATH = "mlops-platform-dev/vllm/vllm-openai"
URL = f"{REGISTRY}/{REPO_PATH}"
VARIABLE = "TF_VAR_enable_session_image_repository"
EXPRESSION = "${{ github.event.inputs.session_image || 'false' }}"
GATE = "github.event.inputs.session_image == 'true'"
TOKEN = "stub-ecr-token"
# What the runbook's sed matches, and so the one form a vLLM image line may have.
SED_MATCH = "image: vllm/vllm-openai:"

# Letters only, so that no digest can look like an account id.
INDEX_DIGEST = "sha256:" + "f" * 64
AMD64 = "sha256:" + "a" * 64
ARM64 = "sha256:" + "b" * 64
ATTESTATION = "sha256:" + "c" * 64
OTHER = "sha256:" + "d" * 64

STUB_SKOPEO = """#!/bin/bash
# Stands in for skopeo. Each call is one line of the log, arguments included.
# Where it fails it says what skopeo might: the destination and a role ARN.
echo "skopeo $*" >> "$STUB_LOG"
noise() {
  echo "FATA[0000] $1 $STUB_REGISTRY/some/repo: denied: User: arn:aws:sts::123456789012:assumed-role/stub is not authorized" >&2
}
case "$1" in
  --version) echo "skopeo version 0.0.0-stub" ;;
  inspect)
    [ -n "$STUB_INSPECT_FAIL" ] && { echo "toomanyrequests: rate limit" >&2; exit 1; }
    case " $* " in
      *" --raw "*) cat "$STUB_DIR/manifest.json" ;;
      *" --config "*) cat "$STUB_DIR/config.json" ;;
      *) echo "stub skopeo: unexpected inspect: $*" >&2; exit 97 ;;
    esac ;;
  manifest-digest)
    # As skopeo does: the SHA-256 of the file's bytes.
    if command -v sha256sum >/dev/null; then sum=$(sha256sum "$2"); else sum=$(shasum -a 256 "$2"); fi
    echo "sha256:${sum%% *}" ;;
  login)
    cat > "$STUB_DIR/login-stdin"
    [ -n "$STUB_LOGIN_FAIL" ] && { noise "authenticating creds for"; exit 1; }
    # As skopeo does: the credential goes into the file it was told to use.
    while [ $# -gt 0 ]; do
      [ "$1" = "--authfile" ] && { echo '{"auths": {}}' > "$2"; echo "$2" > "$STUB_DIR/authfile-path"; }
      shift
    done
    echo "Login Succeeded!" ;;
  copy)
    [ -n "$STUB_COPY_FAIL" ] && { noise "writing manifest to"; exit 1; }
    [ -n "$STUB_COPY_SLEEP" ] && { noise "retrying, toomanyrequests from"; touch "$STUB_DIR/copy-started"; sleep 30; }
    # What the repository then holds: the digest that was asked for, unless
    # the test says the registry ended up with something else, or nothing.
    [ -n "$STUB_ECR_AFTER_MISSING" ] && exit 0
    for arg in "$@"; do
      case "$arg" in docker://docker.io/*) src="$arg" ;; esac
    done
    echo "${STUB_ECR_AFTER:-${src##*@}}" > "$STUB_DIR/ecr-digest" ;;
  *) echo "stub skopeo: unexpected call: $*" >&2; exit 97 ;;
esac
"""

STUB_AWS = """#!/bin/bash
# Stands in for the AWS CLI: the ECR token, the digest under the tag, and the
# repository lookup of the workflow's preflight.
echo "aws $*" >> "$STUB_LOG"
denied="An error occurred (AccessDeniedException): User: arn:aws:sts::123456789012:assumed-role/stub is not authorized"
case "$1 $2" in
  "ecr get-login-password")
    [ -n "$STUB_TOKEN_FAIL" ] && { echo "$denied" >&2; exit 254; }
    echo "$STUB_TOKEN" ;;
  "ecr describe-images")
    if [ -n "$STUB_DESCRIBE_FAIL" ]; then
      echo "An error occurred (RepositoryNotFoundException): not in the registry with id '123456789012'" >&2
      exit 254
    fi
    # Another query or output format gets what the real CLI would give for
    # it: not one digest on one line.
    case " $* " in
      *" --query imageDetails[0].imageDigest --output text "*) ;;
      *) echo '{"imageDetails": [{"imageDigest": "unexpected query"}]}'; exit 0 ;;
    esac
    if [ -f "$STUB_DIR/ecr-digest" ]; then
      cat "$STUB_DIR/ecr-digest"
    else
      echo "An error occurred (ImageNotFoundException) when calling the DescribeImages operation" >&2
      exit 254
    fi ;;
  "ecr describe-repositories")
    case "$STUB_REPOSITORY" in
      exists) echo "mlops-platform-dev/vllm/vllm-openai" ;;
      missing) echo "An error occurred (RepositoryNotFoundException): not in the registry with id '123456789012'" >&2; exit 254 ;;
      denied) echo "$denied" >&2; exit 254 ;;
      *) echo "Could not connect to the endpoint URL for 123456789012" >&2; exit 255 ;;
    esac ;;
  *) echo "stub aws: unexpected call: $*" >&2; exit 97 ;;
esac
"""


def _index(media_type: str) -> str:
    """A multi-arch index as Docker Hub serves one: arm64 first, and an
    attestation entry, so that 'the first' and 'the last' are both wrong."""
    child = (
        "application/vnd.oci.image.manifest.v1+json"
        if "oci" in media_type
        else "application/vnd.docker.distribution.manifest.v2+json"
    )
    entries = [
        (ARM64, {"architecture": "arm64", "os": "linux"}),
        (AMD64, {"architecture": "amd64", "os": "linux"}),
        (ATTESTATION, {"architecture": "unknown", "os": "unknown"}),
    ]
    return json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": media_type,
            "manifests": [
                {"mediaType": child, "size": 8684, "digest": digest, "platform": platform}
                for digest, platform in entries
            ],
        },
        indent=3,
    )


DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
# One image under the tag. The trailing newline is part of what is hashed.
SINGLE = (
    json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
            "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "size": 1},
            "layers": [],
        }
    )
    + "\n"
)
SINGLE_DIGEST = "sha256:" + hashlib.sha256(SINGLE.encode()).hexdigest()

# The shebang's shell, which on macOS is bash 3.2. A second bash only when it
# is another binary: on Ubuntu /bin/bash and /usr/bin/bash are the same file.
PRIMARY = "/bin/bash" if Path("/bin/bash").exists() else (shutil.which("bash") or "bash")
_other = shutil.which("bash")
SHELLS = [PRIMARY] + (
    [_other] if _other and os.path.realpath(_other) != os.path.realpath(PRIMARY) else []
)
# For the few cases that run under each shell.
each_shell = pytest.mark.parametrize("stage", SHELLS, indirect=True)


@pytest.fixture(scope="module")
def stub_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The stubs, written once. What each test wants of them goes through
    STUB_DIR, STUB_LOG and the other STUB_ variables."""
    jq = shutil.which("jq")
    if jq is None:
        pytest.skip("jq is not installed")
    bindir = tmp_path_factory.mktemp("stubs")
    for name, body in (("skopeo", STUB_SKOPEO), ("aws", STUB_AWS)):
        stub = bindir / name
        stub.write_text(body)
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    (bindir / "jq").symlink_to(jq)
    return bindir


class Stage:
    """What the stubs serve to one test, and the log of their calls."""

    def __init__(self, tmp_path: Path, shell: str, bindir: Path) -> None:
        self.shell = shell
        self.bin = bindir
        self.dir = tmp_path / "stub"
        self.dir.mkdir()
        self.tmp = tmp_path / "tmp"
        self.tmp.mkdir()
        self.log = tmp_path / "calls.log"
        self.log.touch()
        self.summary = tmp_path / "summary.md"
        self.examples = tmp_path / "examples"
        self.examples.mkdir()
        self.serve(_index(DOCKER_LIST))
        (self.dir / "config.json").write_text('{"architecture": "amd64", "os": "linux"}')
        self.manifests("v9.9.9")

    def serve(self, manifest: str) -> None:
        (self.dir / "manifest.json").write_text(manifest)

    def holds(self, answer: str) -> None:
        """What `aws ecr describe-images` prints for the tag before any copy."""
        (self.dir / "ecr-digest").write_text(answer + "\n")

    def manifests(self, *references: str) -> None:
        """One file per reference; a bare tag means `vllm/vllm-openai:<tag>`."""
        for path in self.examples.glob("*.yaml"):
            path.unlink()
        for number, reference in enumerate(references):
            if "vllm" not in reference:
                reference = f"vllm/vllm-openai:{reference}"
            (self.examples / f"service-{number}.yaml").write_text(
                "# image: vllm/vllm-openai:v0.0.1 in a comment is not a reference\n"
                "spec:\n  containers:\n"
                f"      - name: kserve-container\n        image: {reference}\n"
                "      - name: route-allowlist\n        image: quay.io/nginx/nginx-unprivileged:1\n"
            )

    def env(self, path: str | None = None, **extra: str) -> dict[str, str]:
        return {
            "PATH": path if path is not None else f"{self.bin}:/usr/bin:/bin",
            "STUB_LOG": str(self.log),
            "STUB_DIR": str(self.dir),
            "STUB_TOKEN": TOKEN,
            "STUB_REGISTRY": REGISTRY,
            "EXAMPLES_DIR": str(self.examples),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "TMPDIR": str(self.tmp),
            **extra,
        }

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def run(
        self, *args: str, path: str | None = None, **extra: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        result = subprocess.run(
            [self.shell, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=self.env(path, **extra),
        )
        return result, self.calls()


@pytest.fixture
def stage(tmp_path: Path, stub_bin: Path, request: pytest.FixtureRequest) -> Stage:
    return Stage(tmp_path, getattr(request, "param", PRIMARY), stub_bin)


def _calls(calls: list[str], prefix: str) -> list[str]:
    return [call for call in calls if call.startswith(prefix)]


def _vllm_image_lines() -> list[str]:
    """Every `image:` line of the real examples that names the vLLM image."""
    lines = []
    for path in sorted(EXAMPLES.glob("*.yaml")):
        lines += re.findall(r"(?m)^[\s-]*(image:.*vllm-openai.*)$", path.read_text())
    return lines


def _example_tag() -> str:
    tags = {line.removeprefix(SED_MATCH).split()[0] for line in _vllm_image_lines()}
    assert len(tags) == 1, tags
    return tags.pop()


# --- the script ---------------------------------------------------------------


def test_script_is_executable() -> None:
    assert os.access(SCRIPT, os.X_OK)


def test_the_header_says_it_has_not_run() -> None:
    """Rules for claims: the script may not read as if a copy had been made."""
    header = SCRIPT.read_text().split("\ncase ")[0]
    assert "not run against a registry" in header
    assert "not signature-verified" in header
    # And it does not claim more for the account id than it does.
    assert "That is all it covers" in header


def test_every_vllm_image_line_in_the_examples_has_the_form_the_sed_rewrites() -> None:
    """The runbook rewrites `image: vllm/vllm-openai:` and nothing else. A
    line with `docker.io/` in front, in quotes, with two spaces or with a
    digest would stay on Docker Hub, and nothing would say so."""
    lines = _vllm_image_lines()
    assert lines, "no vLLM image line in the examples"
    for line in lines:
        assert re.fullmatch(r"image: vllm/vllm-openai:[A-Za-z0-9_][A-Za-z0-9._-]*", line), line
    assert f"s#{SED_MATCH}#image: $SESSION_IMAGE:#" in RUNBOOK.read_text()
    assert len(lines) == sum(
        path.read_text().count("vllm/vllm-openai:") for path in EXAMPLES.glob("*.yaml")
    ), "a vLLM reference somewhere other than an image line"


def test_the_tag_is_the_one_the_example_manifests_carry(stage: Stage) -> None:
    """The real examples, not the fixture: Renovate bumps those lines."""
    result, calls = stage.run(URL, EXAMPLES_DIR=str(EXAMPLES))
    assert result.returncode == 0, result.stderr
    tag = _example_tag()
    (inspect,) = _calls(calls, "skopeo inspect")
    assert inspect.endswith(f"docker://docker.io/vllm/vllm-openai:{tag}")
    (copy,) = _calls(calls, "skopeo copy")
    assert copy.endswith(f"docker://{URL}:{tag}")


def test_the_tag_is_written_nowhere_else() -> None:
    """Neither the script nor the workflow names a version or a digest: a
    second copy of the tag would be one Renovate does not bump."""
    for path in (SCRIPT, WORKFLOW):
        text = path.read_text()
        assert not re.search(r"vllm-openai[:@][A-Za-z0-9]", text), path
        assert not re.search(r"sha256:[a-f0-9]{64}", text), path
    assert _example_tag() not in SCRIPT.read_text()


@each_shell
@pytest.mark.parametrize("media_type", [DOCKER_LIST, OCI_INDEX])
def test_an_index_resolves_to_the_linux_amd64_manifest(stage: Stage, media_type: str) -> None:
    stage.serve(_index(media_type))
    result, calls = stage.run(URL)
    assert result.returncode == 0, result.stderr
    (copy,) = _calls(calls, "skopeo copy")
    assert f"docker://docker.io/vllm/vllm-openai@{AMD64} " in copy
    for wrong in (ARM64, ATTESTATION, INDEX_DIGEST):
        assert wrong not in copy
    assert f"Docker Hub linux/amd64 digest: {AMD64}" in result.stdout
    assert f"ECR digest: {AMD64}" in result.stdout
    assert re.search(r"Copied in \d+ s", result.stdout)
    assert media_type in result.stdout


def test_an_index_without_a_media_type_is_still_an_index(stage: Stage) -> None:
    """The field is optional in an OCI index."""
    index = json.loads(_index(OCI_INDEX))
    del index["mediaType"]
    stage.serve(json.dumps(index))
    result, calls = stage.run(URL)
    assert result.returncode == 0, result.stderr
    assert f"@{AMD64} " in _calls(calls, "skopeo copy")[0]


def test_an_index_with_no_linux_amd64_manifest_is_exit_1(stage: Stage) -> None:
    stage.serve(_index(DOCKER_LIST).replace('"amd64"', '"riscv64"'))
    result, calls = stage.run(URL)
    assert result.returncode == 1
    assert "exactly one linux/amd64" in result.stderr
    assert not _calls(calls, "skopeo copy") and not _calls(calls, "skopeo login")


@pytest.mark.parametrize(
    "manifests",
    [None, "none", 7, {"digest": AMD64}, [AMD64]],
    ids=["absent", "a string", "a number", "an object", "a list of strings"],
)
def test_an_index_whose_manifests_are_not_a_list_of_entries_is_exit_1(
    stage: Stage, manifests: object
) -> None:
    """jq's own exit status (5) and its error must not be the script's."""
    index: dict[str, object] = {"schemaVersion": 2, "mediaType": OCI_INDEX}
    if manifests is not None:
        index["manifests"] = manifests
    stage.serve(json.dumps(index))
    result, calls = stage.run(URL)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "the index for vllm/vllm-openai:v9.9.9" in result.stderr
    assert not _calls(calls, "aws") and not _calls(calls, "skopeo copy")


def test_what_is_not_json_is_exit_1(stage: Stage) -> None:
    stage.serve("<html>Too Many Requests</html>")
    result, calls = stage.run(URL)
    assert result.returncode == 1
    assert "is not JSON" in result.stderr
    assert not _calls(calls, "aws")


def test_two_linux_amd64_manifests_are_refused_not_guessed(stage: Stage) -> None:
    stage.serve(_index(DOCKER_LIST).replace('"arm64"', '"amd64"'))
    result, calls = stage.run(URL)
    assert result.returncode == 1
    assert not _calls(calls, "skopeo copy")


@each_shell
def test_a_single_manifest_is_copied_by_its_own_digest(stage: Stage) -> None:
    """No index: the digest is that of the bytes served, newline included."""
    stage.serve(SINGLE)
    result, calls = stage.run(URL)
    assert result.returncode == 0, result.stderr
    (copy,) = _calls(calls, "skopeo copy")
    assert f"docker://docker.io/vllm/vllm-openai@{SINGLE_DIGEST} " in copy
    (config,) = [c for c in calls if c.startswith("skopeo inspect") and " --config " in c]
    assert config.endswith(f"@{SINGLE_DIGEST}")
    assert f"ECR digest: {SINGLE_DIGEST}" in result.stdout


def test_a_single_manifest_for_another_platform_is_exit_1(stage: Stage) -> None:
    stage.serve(SINGLE)
    (stage.dir / "config.json").write_text('{"architecture": "arm64", "os": "linux"}')
    result, calls = stage.run(URL)
    assert result.returncode == 1
    assert "linux/arm64, not linux/amd64" in result.stderr
    assert not _calls(calls, "skopeo copy")


def test_an_unknown_manifest_type_is_exit_1(stage: Stage) -> None:
    stage.serve('{"schemaVersion": 1, "mediaType": "application/vnd.docker.v1+prettyjws"}')
    result, calls = stage.run(URL)
    assert result.returncode == 1
    assert "unsupported manifest type" in result.stderr
    assert not _calls(calls, "skopeo copy")


def test_docker_hub_not_answering_is_exit_1_before_ecr_is_touched(stage: Stage) -> None:
    result, calls = stage.run(URL, STUB_INSPECT_FAIL="1")
    assert result.returncode == 1
    assert "could not read vllm/vllm-openai:v9.9.9 from Docker Hub" in result.stderr
    assert "toomanyrequests" in result.stderr, "skopeo's own message is still shown"
    assert not _calls(calls, "aws")


def test_the_copy_is_one_manifest_by_digest_with_the_digest_preserved(stage: Stage) -> None:
    result, calls = stage.run(URL)
    assert result.returncode == 0, result.stderr
    (copy,) = _calls(calls, "skopeo copy")
    words = copy.split()
    assert words[-2:] == [
        f"docker://docker.io/vllm/vllm-openai@{AMD64}",
        f"docker://{URL}:v9.9.9",
    ]
    assert "--preserve-digests" in words
    assert words[words.index("--retry-times") + 1] == "3"
    # The source is one manifest: nothing may widen the copy to the index,
    # and no platform choice is left to skopeo.
    for flag in ("--all", "-a", "--multi-arch", "--override-os", "--override-arch", "--format"):
        assert flag not in words, flag
    # Read back from ECR after the copy, for the same tag in that repository.
    at = [n for n, call in enumerate(calls) if call.startswith("aws ecr describe-images")]
    assert len(at) == 2
    assert at[0] < calls.index(copy) < at[1]
    for n in at:
        describe = calls[n] + " "
        assert f"--repository-name {REPO_PATH} " in describe
        assert f"--registry-id {PLACEHOLDER_ACCOUNT} " in describe
        assert "--region eu-west-1 " in describe
        assert "imageTag=v9.9.9 " in describe


@each_shell
def test_already_there_with_the_same_digest_skips_the_copy(stage: Stage) -> None:
    stage.holds(AMD64)
    result, calls = stage.run(URL)
    assert result.returncode == 0, result.stderr
    assert "Already there with the same digest" in result.stdout
    assert not _calls(calls, "skopeo copy")
    assert not _calls(calls, "skopeo login") and not _calls(calls, "aws ecr get-login-password")
    assert "already there" in stage.summary.read_text()


def test_the_tag_with_another_digest_stops_without_copying(stage: Stage) -> None:
    stage.holds(OTHER)
    result, calls = stage.run(URL)
    assert result.returncode == 1
    assert "ANOTHER digest" in result.stderr and "immutable" in result.stderr
    assert not _calls(calls, "skopeo copy") and not _calls(calls, "skopeo login")
    assert (stage.dir / "ecr-digest").read_text().strip() == OTHER


@pytest.mark.parametrize("answer", ["", "None", "sha256:abc", "null", AMD64 + " " + AMD64])
def test_an_answer_that_is_not_a_digest_before_the_copy_is_exit_2(
    stage: Stage, answer: str
) -> None:
    """No reading is not "another digest": the repository could not be read."""
    stage.holds(answer)
    result, calls = stage.run(URL)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "did not answer with a digest" in result.stderr
    assert "could not read the tag's digest" in result.stderr
    assert "ANOTHER digest" not in result.stderr
    assert not _calls(calls, "skopeo copy") and not _calls(calls, "skopeo login")
    assert not stage.summary.exists(), "nothing was learned, so nothing is summarised"


def test_a_query_other_than_the_one_digest_is_not_read_as_a_digest(stage: Stage) -> None:
    """The stub answers any other --query or --output with another shape, as
    the CLI would; this holds the stub to that, so a typo in the script's
    query fails the tests above and not a session."""
    stage.holds(AMD64)
    env = stage.env()
    asked = ["ecr", "describe-images", "--query", "imageDetails[0].imageDigest", "--output"]
    good = subprocess.run(["aws", *asked, "text"], env=env, capture_output=True, text=True)
    assert good.stdout.strip() == AMD64
    for other in (
        [*asked, "json"],
        ["ecr", "describe-images", "--query", "imageDetails[0].digest", "--output", "text"],
    ):
        out = subprocess.run(["aws", *other], env=env, capture_output=True, text=True).stdout
        assert AMD64 not in out


def test_a_different_digest_after_the_copy_is_exit_1(stage: Stage) -> None:
    result, calls = stage.run(URL, STUB_ECR_AFTER=OTHER)
    assert result.returncode == 1
    assert len(_calls(calls, "skopeo copy")) == 1
    assert "not Docker Hub's" in result.stderr
    assert "Copied in" not in result.stdout
    assert "DIGESTS DIFFER" in stage.summary.read_text()


@pytest.mark.parametrize("answer", ["None", "not-a-digest"])
def test_an_answer_that_is_not_a_digest_after_the_copy_is_exit_1_not_verified(
    stage: Stage, answer: str
) -> None:
    result, calls = stage.run(URL, STUB_ECR_AFTER=answer)
    assert result.returncode == 1, result.stdout + result.stderr
    assert len(_calls(calls, "skopeo copy")) == 1
    assert "could not be read back" in result.stderr and "not verified" in result.stderr
    assert "not Docker Hub's" not in result.stderr
    summary = stage.summary.read_text()
    assert "NOT verified" in summary and "DIGESTS DIFFER" not in summary
    assert "Copied in" not in result.stdout


def test_no_tag_in_the_repository_after_the_copy_is_exit_1_not_verified(stage: Stage) -> None:
    result, _ = stage.run(URL, STUB_ECR_AFTER_MISSING="1")
    assert result.returncode == 1
    assert "does not have the tag" in result.stderr
    assert "NOT verified" in stage.summary.read_text()
    assert "Copied in" not in result.stdout


@each_shell
def test_a_failed_copy_is_exit_1(stage: Stage) -> None:
    result, calls = stage.run(URL, STUB_COPY_FAIL="1")
    assert result.returncode == 1
    assert "the copy failed" in result.stderr
    # Nothing is read back, and nothing claims a copy.
    assert len(_calls(calls, "aws ecr describe-images")) == 1
    assert "Copied in" not in result.stdout
    assert "copy failed" in stage.summary.read_text()


def test_a_repository_that_cannot_be_read_is_exit_2(stage: Stage) -> None:
    result, calls = stage.run(URL, STUB_DESCRIBE_FAIL="1")
    assert result.returncode == 2
    assert "could not read the tag's digest from the repository" in result.stderr
    assert "RepositoryNotFoundException" in result.stderr
    assert PLACEHOLDER_ACCOUNT not in result.stderr, "the account id is taken out of the message"
    assert not _calls(calls, "skopeo copy") and not _calls(calls, "skopeo login")


@pytest.mark.parametrize("failure", ["STUB_TOKEN_FAIL", "STUB_LOGIN_FAIL"])
def test_a_failed_login_is_exit_2_and_nothing_is_copied(stage: Stage, failure: str) -> None:
    """The script sets pipefail: a failed token call is a failed login."""
    result, calls = stage.run(URL, **{failure: "1"})
    assert result.returncode == 2
    assert "login to ECR failed" in result.stderr
    assert not _calls(calls, "skopeo copy")


@pytest.mark.parametrize(
    ("failure", "code", "kept"),
    [
        ("STUB_TOKEN_FAIL", 2, "AccessDeniedException"),
        ("STUB_LOGIN_FAIL", 2, "authenticating creds for"),
        ("STUB_COPY_FAIL", 1, "writing manifest to"),
        ("STUB_DESCRIBE_FAIL", 2, "RepositoryNotFoundException"),
    ],
)
def test_what_skopeo_and_aws_say_on_failure_is_shown_without_the_account_id(
    stage: Stage, failure: str, code: int, kept: str
) -> None:
    """The stubs name the registry host and a role ARN on stderr, as the real
    tools may. The message is kept and those two are taken out of it; the
    exit status is still the tool's failure, not sed's success. This covers
    what the script prints, not what its caller or a later step prints."""
    result, _ = stage.run(URL, **{failure: "1"})
    assert result.returncode == code, result.stdout + result.stderr
    assert kept in result.stderr, "the tool's own message is still shown"
    for text in (
        result.stdout,
        result.stderr,
        stage.summary.read_text() if stage.summary.exists() else "",
    ):
        assert PLACEHOLDER_ACCOUNT not in text
        assert not re.search(r"\d{12}", text)
        assert REGISTRY not in text and "dkr.ecr" not in text
    if failure in ("STUB_LOGIN_FAIL", "STUB_COPY_FAIL"):
        assert "<registry>" in result.stderr and "<account>" in result.stderr


def test_the_token_goes_in_on_stdin_and_is_never_an_argument(stage: Stage) -> None:
    result, calls = stage.run(URL)
    assert result.returncode == 0, result.stderr
    assert (stage.dir / "login-stdin").read_text().strip() == TOKEN
    assert all(TOKEN not in call for call in calls), "the token was passed as an argument"
    assert TOKEN not in result.stdout + result.stderr
    assert TOKEN not in stage.summary.read_text()
    (login,) = _calls(calls, "skopeo login")
    words = login.split()
    assert "--password-stdin" in words and "--password" not in words and "-p" not in words
    assert words[words.index("--username") + 1] == "AWS"
    assert words[-1] == REGISTRY
    (token_call,) = _calls(calls, "aws ecr get-login-password")
    assert "--region eu-west-1" in token_call
    # The stub wrote the credential file where it was told to, as skopeo
    # does: under the script's own directory in TMPDIR, which is gone when
    # the script ends. The copy got that file for the destination only.
    auth = Path((stage.dir / "authfile-path").read_text().strip())
    assert auth == Path(words[words.index("--authfile") + 1])
    assert auth.parent.parent == stage.tmp
    assert not auth.exists() and list(stage.tmp.iterdir()) == []
    copy = _calls(calls, "skopeo copy")[0].split()
    assert copy[copy.index("--dest-authfile") + 1] == str(auth)
    assert calls.index(login) < calls.index(_calls(calls, "skopeo copy")[0])


def test_a_terminated_script_still_removes_its_directory_and_the_credential(
    stage: Stage,
) -> None:
    """`timeout` in the workflow signals the process group; so does this. The
    stub copy sleeps, with the credential file already written."""
    process = subprocess.Popen(
        [stage.shell, str(SCRIPT), URL],
        env=stage.env(STUB_COPY_SLEEP="1"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not (stage.dir / "copy-started").exists():
            assert process.poll() is None, "the script ended before the copy"
            assert time.monotonic() < deadline, "the copy never started"
            time.sleep(0.02)
        (work,) = list(stage.tmp.iterdir())
        assert (work / "auth.json").exists(), "the credential is on disk during the copy"
        os.killpg(process.pid, signal.SIGTERM)
        assert process.wait(timeout=20) == 143
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    assert list(stage.tmp.iterdir()) == []
    # What skopeo had said is shown before the directory goes, redacted.
    assert process.stderr is not None
    shown = process.stderr.read()
    assert "retrying, toomanyrequests from" in shown
    assert REGISTRY not in shown and not re.search(r"(?<![0-9a-f])\d{12}(?![0-9a-f])", shown)


def test_a_digest_with_twelve_digits_in_a_row_is_not_taken_for_an_account_id(
    stage: Stage,
) -> None:
    """About one sha256 in fourteen has such a run. The account id beside it
    in the same message still goes."""
    digest = "sha256:cc123456789012dd" + "e" * 48
    function = re.search(r"(?ms)^redact\(\) \{\n.*?^\}\n", SCRIPT.read_text())
    assert function, "redact() not found in the script"
    message = (
        f"blob {digest} denied: arn:aws:sts::210987654321:assumed-role/r, registry id 210987654321"
    )
    result = subprocess.run(
        [
            stage.shell,
            "-c",
            f'REGISTRY_HOST=x\n{function.group(0)}\nprintf "%s\\n" "$1" | redact',
            "redact",
            message,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert digest in result.stdout
    assert "210987654321" not in result.stdout
    assert result.stdout.count("<account>") == 2


def test_the_summary_has_the_path_and_digests_and_the_script_prints_no_registry_host(
    stage: Stage,
) -> None:
    """On a run that succeeds, neither the summary nor the script's output
    has the registry host or twelve digits in a row. That is a statement
    about this script only: the workflow's other steps print the account id."""
    result, _ = stage.run(URL)
    assert result.returncode == 0, result.stderr
    summary = stage.summary.read_text()
    assert summary.count(AMD64) == 2, "both digests, Docker Hub's and ECR's"
    assert REPO_PATH in summary and "v9.9.9" in summary
    assert re.search(r"copied in \d+ s", summary)
    for text in (summary, result.stdout, result.stderr):
        assert not re.search(r"\d{12}", text), "twelve digits: an account id"
        assert "dkr.ecr" not in text and "amazonaws.com" not in text


def test_no_summary_file_is_not_an_error(stage: Stage) -> None:
    result, _ = stage.run(URL, GITHUB_STEP_SUMMARY="")
    assert result.returncode == 0, result.stderr
    assert not stage.summary.exists()


def test_the_version_of_skopeo_is_printed_first(stage: Stage) -> None:
    result, calls = stage.run(URL)
    assert calls[0] == "skopeo --version"
    assert result.stdout.startswith("skopeo version")


@each_shell
def test_two_tags_are_exit_2(stage: Stage) -> None:
    stage.manifests("v9.9.9", "v9.9.8")
    result, calls = stage.run(URL)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "more than one vllm/vllm-openai tag" in result.stderr
    assert "v9.9.9" in result.stderr and "v9.9.8" in result.stderr
    assert calls == ["skopeo --version"], "nothing is asked of a registry"


def test_no_vllm_image_line_is_exit_2(stage: Stage) -> None:
    stage.manifests()
    (stage.examples / "other.yaml").write_text("image: quay.io/nginx/nginx-unprivileged:1\n")
    result, calls = stage.run(URL)
    assert result.returncode == 2
    assert "no 'image: vllm/vllm-openai:<tag>' line" in result.stderr
    assert calls == ["skopeo --version"]


@pytest.mark.parametrize(
    "reference",
    [
        "docker.io/vllm/vllm-openai:v9.9.9",
        "index.docker.io/vllm/vllm-openai:v9.9.9",
        '"vllm/vllm-openai:v9.9.9"',
        "'vllm/vllm-openai:v9.9.9'",
        " vllm/vllm-openai:v9.9.9",
        "vllm/vllm-openai@sha256:" + "a" * 64,
        "vllm/vllm-openai:v9.9.9@sha256:" + "a" * 64,
        "vllm/vllm-openai",
        "vllm/vllm-openai:",
        "ghcr.io/someone/vllm-openai:v9.9.9",
    ],
)
def test_a_vllm_image_line_the_sed_would_not_rewrite_is_exit_2(
    stage: Stage, reference: str
) -> None:
    """Beside a line in the good form, so that it is the odd line that stops
    the script and not the lack of a tag."""
    stage.manifests("v9.9.9", reference)
    result, calls = stage.run(URL)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "would leave them on Docker Hub" in result.stderr
    assert reference.strip() in result.stderr
    assert calls == ["skopeo --version"]


def test_the_same_tag_in_two_files_is_one_tag(stage: Stage) -> None:
    stage.manifests("v9.9.9", "v9.9.9")
    result, _ = stage.run(URL)
    assert result.returncode == 0, result.stderr


BAD_ARGUMENTS: list[tuple[str, ...]] = [
    (),
    (URL, URL),
    ("",),
    (f"{REGISTRY}/vllm/vllm-openai",),
    (f"{REGISTRY}/mlops-platform-dev/vllm/vllm-openai:v1",),
    (f"{REGISTRY}/mlops-platform-dev/vllm/vllm-openai/",),
    (f"{REGISTRY}/mlops-platform-dev/vllm/other",),
    (f"{REGISTRY}/Mlops/vllm/vllm-openai",),
    (f"{REGISTRY}/mlops-platform-dev/../vllm/vllm-openai",),
    (f"docker://{URL}",),
    (f"https://{URL}",),
    (f"12345678901.dkr.ecr.eu-west-1.amazonaws.com/{REPO_PATH}",),
    (f"1234567890123.dkr.ecr.eu-west-1.amazonaws.com/{REPO_PATH}",),
    (f"<account>.dkr.ecr.eu-west-1.amazonaws.com/{REPO_PATH}",),
    (f"{PLACEHOLDER_ACCOUNT}.dkr.ecr.EU-WEST-1.amazonaws.com/{REPO_PATH}",),
    (f"{PLACEHOLDER_ACCOUNT}.dkr.ecr..amazonaws.com/{REPO_PATH}",),
    (f"{PLACEHOLDER_ACCOUNT}.dkr.ecr.eu-west-1.amazonaws.com.example.org/{REPO_PATH}",),
    (f"public.ecr.aws/{REPO_PATH}",),
    (f"docker.io/{REPO_PATH}",),
    (f"{URL}\n{URL}",),
    (f"{URL} --all",),
    ("--nonsense",),
]


@pytest.mark.parametrize("args", BAD_ARGUMENTS)
def test_bad_arguments_are_exit_2_and_nothing_is_called(
    stage: Stage, args: tuple[str, ...]
) -> None:
    result, calls = stage.run(*args)
    assert result.returncode == 2, result.stdout + result.stderr
    assert result.stderr.strip()
    assert calls == []


@each_shell
def test_a_bad_argument_is_exit_2_under_each_shell(stage: Stage) -> None:
    result, calls = stage.run(f"{URL}:v1")
    assert result.returncode == 2
    assert calls == []


def test_help_prints_the_header_and_calls_nothing(stage: Stage) -> None:
    result, calls = stage.run("--help")
    assert result.returncode == 0
    assert "Exit codes:" in result.stdout and "Usage:" in result.stdout
    assert calls == []


@pytest.mark.parametrize("missing", ["skopeo", "jq", "aws"])
def test_a_missing_tool_is_exit_2_with_its_name(stage: Stage, tmp_path: Path, missing: str) -> None:
    # A directory of its own with two of the three, and nothing else on
    # PATH: the runner's own skopeo or aws must not be found.
    partial = tmp_path / "partial"
    partial.mkdir()
    for name in {"skopeo", "jq", "aws"} - {missing}:
        (partial / name).symlink_to(stage.bin / name)
    result, calls = stage.run(URL, path=str(partial))
    assert result.returncode == 2, result.stdout + result.stderr
    assert f"{missing} not found" in result.stderr
    assert calls == []


# --- the workflow -------------------------------------------------------------


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def _deploy_steps() -> list[dict]:
    return _workflow()["jobs"]["deploy-infra-aws"]["steps"]


def _names() -> list[str]:
    return [step.get("name", "") for step in _deploy_steps()]


def _step(name: str) -> dict:
    return _deploy_steps()[_names().index(name)]


def _filled(run: str) -> str:
    """A step's script as the runner would write it, for the dev environment."""
    filled = run.replace("${{ env.AWS_REGION }}", _workflow()["env"]["AWS_REGION"]).replace(
        "${{ github.event.inputs.environment }}", "dev"
    )
    assert "${{" not in filled, filled
    return filled


COPY_STEP = "Copy the vLLM image to the session repository"
PREFLIGHT = "Session image preflight (ECR token and repository access)"
STAGE_1 = "Terraform Apply - Stage 1 (EKS Infrastructure)"
STAGE_2 = "Terraform Apply - Stage 2 (Kubernetes Resources)"


def test_the_input_is_off_by_default_and_says_what_it_needs() -> None:
    # PyYAML reads the key `on` as True.
    declared = _workflow()[True]["workflow_dispatch"]["inputs"]["session_image"]
    assert declared["type"] == "boolean"
    assert declared["default"] is False
    assert declared["required"] is False
    description = declared["description"]
    assert "bootstrap" in description and "ecr:" in description
    assert "not yet run" in description, "Rules for claims"


def test_both_jobs_pass_the_variable_with_the_same_expression() -> None:
    """A push or a pull request has no inputs, so the fallback is what the
    plan uses: it must be the variable's default, false."""
    jobs = _workflow()["jobs"]
    with_network = {
        n for n, j in jobs.items() if "TF_VAR_enable_network_policy" in (j.get("env") or {})
    }
    with_image = {n for n, j in jobs.items() if VARIABLE in (j.get("env") or {})}
    assert with_image == with_network == {"terraform-plan-aws", "deploy-infra-aws"}
    for name in with_image:
        assert jobs[name]["env"][VARIABLE] == EXPRESSION, name
    variables = (DEV / "variables.tf").read_text()
    block = variables[variables.index('variable "enable_session_image_repository"') :]
    assert re.search(r"default\s*=\s*false", block[: block.index("\n}\n")])
    # Nowhere else: a step-level or a third copy could disagree with these.
    assert WORKFLOW.read_text().count(VARIABLE) == 2


def test_the_preflight_is_before_terraform_and_only_with_the_input() -> None:
    names = _names()
    preflight = names.index(PREFLIGHT)
    assert (
        names.index("Configure AWS credentials (OIDC)") < preflight < names.index("Terraform Init")
    )
    step = _step(PREFLIGHT)
    assert step["if"] == GATE
    assert "continue-on-error" not in step, "a role without the actions stops the deploy here"
    run = step["run"]
    assert "aws ecr get-login-password" in run and "> /dev/null" in run
    assert "ecr-public" not in run
    assert "--repository-names" in run
    assert (
        'repository="mlops-platform-${{ github.event.inputs.environment }}/vllm/vllm-openai"' in run
    )
    # Read-only: the two calls and nothing that creates or changes.
    assert re.findall(r"aws ecr ([a-z-]+)", run) == ["get-login-password", "describe-repositories"]
    assert "::error::" in run and "bootstrap" in run and "session_image" in run


def _preflight(stage: Stage, **extra: str) -> subprocess.CompletedProcess[str]:
    """The step's script, run as the runner runs one: `bash -e`, no pipefail."""
    script = stage.dir / "preflight.sh"
    script.write_text(_filled(_step(PREFLIGHT)["run"]))
    return subprocess.run(
        [stage.shell, "-e", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=stage.env(**extra),
    )


@pytest.mark.parametrize("repository", ["missing", "exists"])
def test_the_preflight_passes_when_the_role_may_ask_for_the_repository(
    stage: Stage, repository: str
) -> None:
    """Before the first deploy there is no repository: "not found" is the
    answer a role with the permission is expected to get (not tried on AWS)."""
    result = _preflight(stage, STUB_REPOSITORY=repository)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::error::" not in result.stdout
    calls = stage.calls()
    assert [" ".join(call.split()[:3]) for call in calls] == [
        "aws ecr get-login-password",
        "aws ecr describe-repositories",
    ]
    assert "--repository-names mlops-platform-dev/vllm/vllm-openai " in calls[1]
    assert "--region eu-west-1 " in calls[1]
    assert TOKEN not in result.stdout + result.stderr, "the token goes nowhere"


def test_the_preflight_stops_a_role_that_may_not_describe_the_repository(stage: Stage) -> None:
    result = _preflight(stage, STUB_REPOSITORY="denied")
    assert result.returncode == 1
    assert "::error::The deploy role may not describe the ECR repository" in result.stdout
    assert "bootstrap" in result.stdout
    assert PLACEHOLDER_ACCOUNT not in result.stdout + result.stderr, "the ARN is not printed"


def test_the_preflight_stops_on_any_other_answer_and_shows_it_without_the_account(
    stage: Stage,
) -> None:
    result = _preflight(stage, STUB_REPOSITORY="unreachable")
    assert result.returncode == 1
    assert "::error::Could not ask ECR" in result.stdout
    assert "Could not connect to the endpoint URL for <account>" in result.stdout
    assert PLACEHOLDER_ACCOUNT not in result.stdout + result.stderr


def test_the_preflight_stops_a_role_without_the_token(stage: Stage) -> None:
    result = _preflight(stage, STUB_TOKEN_FAIL="1")
    assert result.returncode == 1
    assert "::error::The deploy role cannot get an ECR authorisation token" in result.stdout
    assert len(stage.calls()) == 1, "the repository is not asked for after that"
    # AWS names the role by ARN in that error; it is not shown.
    for text in (result.stdout, result.stderr):
        assert "arn:aws" not in text and not re.search(r"\d{12}", text)


def test_the_runbook_says_what_the_preflight_does_not_show() -> None:
    runbook = RUNBOOK.read_text()
    before = runbook[runbook.index("## Before the session") : runbook.index("## Deploy")]
    assert "a describe of the repository by name" in before
    assert "It cannot try the rest" in before
    assert "already billing" in re.sub(r"\s+", " ", before)
    comment = WORKFLOW.read_text()
    assert "What this cannot show" in comment


def test_the_copy_step_is_between_the_stages_and_cannot_fail_the_deploy() -> None:
    names = _names()
    assert names.index(STAGE_1) < names.index(COPY_STEP) < names.index(STAGE_2)
    assert names.index(COPY_STEP) == names.index(STAGE_1) + 1
    step = _step(COPY_STEP)
    assert step["if"] == GATE
    assert step["continue-on-error"] is True
    assert 0 < step["timeout-minutes"] <= 30
    run = step["run"]
    assert "./scripts/copy-session-image.sh" in run
    # A stuck copy ends as an ordinary failure, inside the step's own limit,
    # which is inside the job's.
    inner = re.search(r"timeout -k \d+s (\d+)m ", run)
    assert inner and int(inner.group(1)) < step["timeout-minutes"]
    assert step["timeout-minutes"] < _workflow()["jobs"]["deploy-infra-aws"]["timeout-minutes"]
    # A failure is said on the run, and the step still reads as failed.
    assert "::warning::" in run and "exit 1" in run
    assert "unmodified" in run


def test_the_steps_are_the_only_ones_gated_on_the_input() -> None:
    gated = [step.get("name") for step in _deploy_steps() if GATE in str(step.get("if", ""))]
    assert gated == [PREFLIGHT, COPY_STEP]
    for name, job in _workflow()["jobs"].items():
        if name == "deploy-infra-aws":
            continue
        for step in job["steps"]:
            assert "session_image" not in json.dumps(step), f"{name}: {step.get('name')}"


def test_the_copy_step_does_not_print_the_account_id_itself() -> None:
    """GitHub prints a step's script with its expressions filled in, and its
    `env:` block. So the id comes from a command in the script, is masked
    before it is used, and is in no expression and no `env:`. This is about
    that one step: other steps of the job print the id, and the comment and
    the runbook say so."""
    step = _step(COPY_STEP)
    run = step["run"]
    assert "env" not in step
    assert "steps.aws-account" not in run and "account_id }}" not in run
    assert (
        "account_id=$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" in run
    )
    # A failed call gives the warning and stops; the script is not run with
    # an empty id.
    assert run.index('if [ -z "${account_id}" ]') < run.index("::add-mask::")
    assert run.index('echo "::add-mask::${account_id}"') < run.index("repository=")
    assert run.index("repository=") < run.index("./scripts/copy-session-image.sh")
    comment = WORKFLOW.read_text()
    comment = re.sub(r"\n\s*# ?", " ", comment[: comment.index(f"- name: {COPY_STEP}")])
    assert "writes every output to the run summary" in comment
    assert "has not been checked" in comment
    deploy = re.sub(r"\s+", " ", RUNBOOK.read_text())
    assert "includes `vllm_image_repository`, the repository URL" in deploy


def test_the_url_the_step_builds_is_the_repository_terraform_creates(stage: Stage) -> None:
    run = _step(COPY_STEP)["run"]
    (built,) = re.findall(r'repository="([^"\n]*\.dkr\.ecr\.[^"\n]*)"', run)
    workflow = _workflow()
    assert workflow[True]["workflow_dispatch"]["inputs"]["environment"]["options"] == ["dev"]
    url = _filled(built).replace("${account_id}", PLACEHOLDER_ACCOUNT)
    # AWS_REGION is the workflow's own env, so the shell has it.
    url = url.replace("${AWS_REGION}", workflow["env"]["AWS_REGION"])
    assert "$" not in url, url

    storage = STORAGE.read_text()
    block = storage[storage.index('resource "aws_ecr_repository" "vllm"') :]
    name = re.search(r'\n\s*name\s*=\s*"([^"]+)"', block)
    assert name and name.group(1) == "${var.cluster_name}/vllm/vllm-openai"
    variables = (DEV / "variables.tf").read_text()
    cluster = re.search(r'variable "cluster_name" \{.*?default\s*=\s*"([^"]+)"', variables, re.S)
    assert cluster and cluster.group(1) == "mlops-platform-dev"
    path = name.group(1).replace("${var.cluster_name}", cluster.group(1))
    assert url == f"{PLACEHOLDER_ACCOUNT}.dkr.ecr.eu-west-1.amazonaws.com/{path}" == URL
    # It is the URL the admission test admits, and the preflight asks for
    # the same repository by its path.
    fixture = REPO_ROOT / "tests/policies/session-registry/repository-url"
    assert fixture.read_text().strip() == url
    assert f'repository="{path}"' in _filled(_step(PREFLIGHT)["run"])
    # And the script takes it.
    result, _ = stage.run(url)
    assert result.returncode == 0, result.stderr


def test_the_script_is_the_only_place_that_copies_an_image() -> None:
    sources = [
        *sorted((REPO_ROOT / ".github/workflows").glob("*.y*ml")),
        *sorted((REPO_ROOT / "scripts").rglob("*.sh")),
        REPO_ROOT / "Makefile",
    ]
    found = [
        p.name
        for p in sources
        if p.exists() and re.search(r"skopeo(_redacted)?\s+copy", p.read_text())
    ]
    assert found == [SCRIPT.name]
    assert WORKFLOW.read_text().count("copy-session-image.sh") == 1
    # No Docker Hub credential: the copy is anonymous by decision (ADR-023).
    for path in (SCRIPT, WORKFLOW):
        assert not re.search(r"DOCKERHUB|DOCKER_HUB|docker/login-action", path.read_text(), re.I)


def test_the_runbook_and_the_readmes_say_it_is_not_run() -> None:
    runbook = RUNBOOK.read_text()
    deploy = runbook[runbook.index("## Deploy") : runbook.index("### Cancel or recover")]
    assert "-f session_image=true" in deploy
    before = runbook[runbook.index("## Before the session") : runbook.index("## Deploy")]
    assert "session_image" in before
    sweep = runbook[runbook.index("## Sweep") :]
    assert "aws ecr describe-repositories --query 'length(repositories)'" in sweep
    readme = (EXAMPLES / "README.md").read_text()
    section = readme[readme.index("## The vLLM image from the session repository") :]
    section = section[: section.index("\n## ", 5)]
    assert "not run" in section and "not signature-verified" in section
    assert "burst-session.md" in section
    assert "`copy-session-image.sh`" in (REPO_ROOT / "scripts/README.md").read_text()


def test_the_runbook_says_to_mask_the_account_id_in_what_is_kept() -> None:
    """From ECR the imageID and the pull event carry the registry host."""
    runbook = re.sub(r"\s+", " ", RUNBOOK.read_text())
    start = runbook.index(
        "A session can say this path worked only with all of these kept. From ECR"
    )
    passage = runbook[start : start + 600]
    assert "mask it as `<account>` before saving" in passage
    assert "evidence/session-2026-12-31/README.md" in passage
    record = (REPO_ROOT / "docs/evidence/session-2026-12-31/README.md").read_text()
    assert "The account id is masked as `<account>`" in record
