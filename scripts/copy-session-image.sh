#!/bin/bash
set -euo pipefail

# Copy the vLLM image from Docker Hub into the session's ECR repository, by
# digest (ADR-023). Written on 2027-01-02 and not run against a registry: no
# image has been copied and no digest in ECR has been compared. The unit
# tests (tests/unit/test_copy_session_image.py) run it against stubs of
# skopeo and aws, which shows the order of the calls and the exit codes, not
# that skopeo or ECR behave as the stubs do.
#
# GPU nodes pull the image through the NAT gateway, which bills each GiB. A
# repository in the region should bring the layers through the S3 gateway
# endpoint instead (inferred from the route table, not measured). The deploy
# workflow runs this on the runner, outside the VPC, between its two
# Terraform stages, when it is dispatched with session_image=true.
#
# What it does:
#   1. reads the one vLLM tag from the `image: vllm/vllm-openai:<tag>` lines
#      of examples/llm-inference/*.yaml. Renovate bumps those lines, so the
#      tag is written nowhere else;
#   2. finds the digest of the linux/amd64 image manifest under that tag on
#      Docker Hub: the entry of the index for that platform, or, when the tag
#      names one image and not an index, that manifest's own digest;
#   3. if the repository already has the tag with that digest, stops there,
#      successfully. With another digest it stops with exit 1: tags are
#      immutable, and it means the tag moved on Docker Hub or the repository
#      holds something else;
#   4. logs in to ECR (the token goes to skopeo on stdin, into a file that is
#      deleted on exit, also when the script is terminated) and copies that
#      one manifest, addressed by digest, unchanged;
#   5. reads the digest back from ECR and compares it.
#
# The account id: this script's own messages and the step summary name the
# repository by its path, and what skopeo and aws write to stderr is passed
# through a filter that takes out the registry host and any run of twelve
# digits. That is all it covers. What the caller prints is the caller's: a
# shell that echoes the command line shows the argument.
#
# vLLM's image is not signature-verified, from Docker Hub or from ECR. That
# the two digests are equal is the whole integrity claim for the copy.
#
# Usage:
#   ./scripts/copy-session-image.sh <account>.dkr.ecr.eu-west-1.amazonaws.com/mlops-platform-dev/vllm/vllm-openai
#
# The argument is the `vllm_image_repository` output of the dev stack.
# EXAMPLES_DIR points the tag lookup at another directory (the unit tests).
# The work directory is made under TMPDIR.
#
# Every vLLM image line in the examples must read
# `image: vllm/vllm-openai:<tag>`, the form the runbook's sed rewrites. A
# line with `docker.io/` in front, in quotes or with a digest would stay on
# Docker Hub without anyone noticing, so it stops the script.
#
# Needs skopeo, jq and the AWS CLI, and on the caller ecr:GetAuthorizationToken,
# ecr:DescribeImages and the push actions on that repository. Docker Hub is
# read anonymously: its rate limit on a shared address can fail steps 2 or 4.
#
# Exit codes: 0 copied, or already there with the same digest; 1 the copy or
# the comparison failed, or Docker Hub could not be read; 2 the arguments, a
# missing tool, the image lines in the examples, or ECR could not be read or
# logged in to before the copy (is the repository created, and has the role
# the ecr: actions?). 143 when terminated.

case "${1:-}" in
    -h|--help) awk 'NR > 3 && /^#/ { sub(/^# ?/, ""); print; next } NR > 3 { exit }' "$0"; exit 0 ;;
esac
[[ $# -eq 1 ]] || { echo "usage: $0 <account>.dkr.ecr.<region>.amazonaws.com/<cluster name>/vllm/vllm-openai" >&2; exit 2; }

REPO_URL="$1"
# The whole URL is checked before anything is taken from it. Only a
# repository that ends in the image's own name: this script copies one image.
url_re='^([0-9]{12})\.dkr\.ecr\.([a-z]{2}(-[a-z]+)+-[0-9]+)\.amazonaws\.com/([a-z0-9]+([._-][a-z0-9]+)*(/[a-z0-9]+([._-][a-z0-9]+)*)*/vllm/vllm-openai)$'
[[ "$REPO_URL" =~ $url_re ]] || {
    echo "not an ECR repository URL ending in /vllm/vllm-openai (<account>.dkr.ecr.<region>.amazonaws.com/<path>/vllm/vllm-openai)" >&2
    exit 2
}
REGISTRY_ID="${BASH_REMATCH[1]}"
REGION="${BASH_REMATCH[2]}"
REPO_PATH="${BASH_REMATCH[4]}"
REGISTRY_HOST="${REPO_URL%%/*}"

for tool in skopeo jq aws; do
    command -v "$tool" >/dev/null || { echo "$tool not found (this script needs skopeo, jq and the AWS CLI)" >&2; exit 2; }
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
EXAMPLES_DIR="${EXAMPLES_DIR:-${PROJECT_ROOT}/examples/llm-inference}"
IMAGE="vllm/vllm-openai"
SOURCE="docker://docker.io/${IMAGE}"
DIGEST_RE='^sha256:[a-f0-9]{64}$'

skopeo --version

# --- 1. The tag, from the manifests a session applies ---------------------

[[ -d "$EXAMPLES_DIR" ]] || { echo "no such directory: $EXAMPLES_DIR" >&2; exit 2; }
manifests=("$EXAMPLES_DIR"/*.yaml)
[[ -e "${manifests[0]}" ]] || { echo "no *.yaml in $EXAMPLES_DIR" >&2; exit 2; }
# The `image:` lines only, not prose or comments that name the image. grep
# exits 1 when nothing matches; that case is reported below.
lines=$(grep -hE '^[[:space:]-]*image:.*vllm-openai' "${manifests[@]}" |
    sed -E -e 's/^[[:space:]-]*//' -e 's/[[:space:]]+#.*$//' -e 's/[[:space:]]+$//' | sort -u) || true
if [[ -z "$lines" ]]; then
    echo "no 'image: ${IMAGE}:<tag>' line in $EXAMPLES_DIR/*.yaml" >&2
    exit 2
fi
# One space, no quotes, no registry, a tag and no digest: what the runbook's
# sed matches. The test is per line, so one odd line is enough to stop.
line_re="^image: ${IMAGE}:([A-Za-z0-9_][A-Za-z0-9._-]{0,127})\$"
unrecognised=""
references=""
while IFS= read -r line; do
    if [[ "$line" =~ $line_re ]]; then
        references+="${BASH_REMATCH[1]}"$'\n'
    else
        unrecognised+="  $line"$'\n'
    fi
done <<<"$lines"
if [[ -n "$unrecognised" ]]; then
    echo "vLLM image lines in $EXAMPLES_DIR/*.yaml that are not 'image: ${IMAGE}:<tag>'; the runbook's rewrite would leave them on Docker Hub:" >&2
    printf '%s' "$unrecognised" >&2
    exit 2
fi
references="${references%$'\n'}"
if [[ "$references" == *$'\n'* ]]; then
    echo "more than one ${IMAGE} tag in $EXAMPLES_DIR/*.yaml; one image is copied, so they must agree:" >&2
    printf '  %s\n' "${references//$'\n'/$'\n'  }" >&2
    exit 2
fi
TAG="$references"
echo "Tag in the example manifests: $TAG"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/copy-session-image.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

# Takes the registry host and any account id out of a message: a run of
# exactly twelve digits that is not part of a longer run of hexadecimal
# characters. A digest is left whole (about one sha256 in fourteen has twelve
# digits in a row somewhere); another twelve-digit id standing on its own is
# taken out too, which is accepted.
redact() {
    sed -E -e "s/${REGISTRY_HOST//./\\.}/<registry>/g" \
        -e 's/(^|[^0-9a-fA-F])[0-9]{12}([^0-9a-fA-F]|$)/\1<account>\2/g'
}

# A terminated script must still delete the work directory, which holds the
# ECR token once logged in: without this, bash ends on the signal and the
# EXIT trap does not run. bash handles the signal when the command it waits
# for has ended; `timeout` in the workflow signals the whole process group.
# What skopeo had written to stderr is shown first: on a copy that ran out
# of time, its retry and rate-limit messages are what there is to go on.
on_signal() {
    if [[ -s "$WORK/skopeo.err" ]]; then
        redact <"$WORK/skopeo.err" >&2 || true
    fi
    exit 143
}
trap on_signal TERM HUP INT

# skopeo, with what it writes to stderr shown through redact once it has
# ended (not while it runs: during a long copy only its stdout is seen).
# The exit status is skopeo's, not sed's.
skopeo_redacted() {
    local rc=0
    skopeo "$@" 2>"$WORK/skopeo.err" || rc=$?
    redact <"$WORK/skopeo.err" >&2 || true
    : >"$WORK/skopeo.err"
    return "$rc"
}

# --- 2. The linux/amd64 digest on Docker Hub ------------------------------

# The bytes as the registry serves them, in a file: a shell variable would
# drop the trailing newline and the digest would be of something else.
if ! skopeo_redacted inspect --raw --retry-times 3 "${SOURCE}:${TAG}" >"$WORK/manifest.json"; then
    echo "could not read ${IMAGE}:${TAG} from Docker Hub (its anonymous rate limit, or the tag does not exist)" >&2
    exit 1
fi
kind=$(jq -r '
    (.mediaType // "") as $t
    | if $t == "application/vnd.oci.image.index.v1+json"
         or $t == "application/vnd.docker.distribution.manifest.list.v2+json"
         or ($t == "" and has("manifests")) then "index"
      elif $t == "application/vnd.oci.image.manifest.v1+json"
         or $t == "application/vnd.docker.distribution.manifest.v2+json"
         or ($t == "" and has("config") and has("layers")) then "manifest"
      else "unknown" end' "$WORK/manifest.json") || {
    echo "what Docker Hub returned for ${IMAGE}:${TAG} is not JSON" >&2
    exit 1
}
media_type=$(jq -r '.mediaType // "none given"' "$WORK/manifest.json")
echo "Docker Hub serves ${IMAGE}:${TAG} as: $media_type"

case "$kind" in
    index)
        # Attestation entries have the platform unknown/unknown and are not
        # selected. More than one linux/amd64 entry (variants) is refused:
        # which one a node would pull is not this script's guess to make.
        SOURCE_DIGEST=$(jq -r '(.manifests // [])[]
            | select(.platform.os == "linux" and .platform.architecture == "amd64")
            | .digest' "$WORK/manifest.json") || {
            echo "the index for ${IMAGE}:${TAG} could not be read: its manifests are not a list of entries" >&2
            exit 1
        }
        if [[ -z "$SOURCE_DIGEST" || "$SOURCE_DIGEST" == *$'\n'* ]]; then
            echo "the index for ${IMAGE}:${TAG} does not have exactly one linux/amd64 manifest" >&2
            exit 1
        fi
        ;;
    manifest)
        # One image under the tag: the digest of the manifest itself, and the
        # platform from its configuration.
        SOURCE_DIGEST=$(skopeo manifest-digest "$WORK/manifest.json") || {
            echo "could not compute the digest of the manifest" >&2
            exit 1
        }
        platform=$(skopeo_redacted inspect --config --retry-times 3 "${SOURCE}@${SOURCE_DIGEST}" |
            jq -r '"\(.os)/\(.architecture)"') || {
            echo "could not read the image configuration of ${IMAGE}@${SOURCE_DIGEST}" >&2
            exit 1
        }
        [[ "$platform" == "linux/amd64" ]] || {
            echo "${IMAGE}:${TAG} is one image for $platform, not linux/amd64" >&2
            exit 1
        }
        ;;
    *)
        echo "unsupported manifest type for ${IMAGE}:${TAG}: $media_type" >&2
        exit 1
        ;;
esac
[[ "$SOURCE_DIGEST" =~ $DIGEST_RE ]] || { echo "not a sha256 digest: '$SOURCE_DIGEST'" >&2; exit 1; }
echo "Docker Hub linux/amd64 digest: $SOURCE_DIGEST"

# --- 3. What the repository holds -----------------------------------------

# Prints the digest under the tag, or nothing when the tag is not there.
# Fails on any other error, and on an answer that is not a digest: "None" or
# an empty line is not a different image, it is no reading at all.
ecr_digest() {
    local out
    if out=$(aws ecr describe-images --region "$REGION" --registry-id "$REGISTRY_ID" \
        --repository-name "$REPO_PATH" --image-ids "imageTag=${TAG}" \
        --query 'imageDetails[0].imageDigest' --output text 2>"$WORK/ecr.err"); then
        if [[ "$out" =~ $DIGEST_RE ]]; then
            printf '%s\n' "$out"
            return 0
        fi
        echo "  aws ecr describe-images did not answer with a digest: '$(head -c 200 <<<"$out" | redact)'" >&2
        return 1
    fi
    if grep -q 'ImageNotFoundException' "$WORK/ecr.err"; then
        return 0
    fi
    redact <"$WORK/ecr.err" | sed 's/^/  /' >&2
    return 1
}

summary() {
    [[ -n "${GITHUB_STEP_SUMMARY:-}" ]] || return 0
    # The repository path and the digests only. The registry host, which
    # carries the account id, is not written here.
    {
        echo "### Session copy of the vLLM image"
        echo ""
        echo "| | |"
        echo "|---|---|"
        echo "| Repository | \`${REPO_PATH}\` |"
        echo "| Tag | \`${TAG}\` |"
        echo "| Docker Hub, linux/amd64 | \`${SOURCE_DIGEST}\` |"
        echo "| ECR | \`$2\` |"
        echo "| Result | $1 |"
    } >>"$GITHUB_STEP_SUMMARY"
}

echo "Repository: $REPO_PATH ($REGION)"
if ! present=$(ecr_digest); then
    echo "could not read the tag's digest from the repository: is it created (session_image on, stage 1 green), and may the role call ecr:DescribeImages?" >&2
    exit 2
fi
if [[ -n "$present" ]]; then
    echo "ECR digest: $present"
    if [[ "$present" == "$SOURCE_DIGEST" ]]; then
        echo "Already there with the same digest; nothing copied (${SECONDS} s)."
        summary "already there, nothing copied (${SECONDS} s)" "$present"
        exit 0
    fi
    echo "the repository has ${TAG} with ANOTHER digest. Tags are immutable, so nothing is overwritten: the tag moved on Docker Hub, or the repository holds something else." >&2
    summary "stopped: the tag is there with another digest" "$present"
    exit 1
fi

# --- 4. Log in and copy ---------------------------------------------------

# The token is read from stdin and kept in a file under $WORK, which the
# exit trap deletes. It is never an argument and never printed.
AUTH_FILE="$WORK/auth.json"
if ! aws ecr get-login-password --region "$REGION" 2>"$WORK/token.err" |
    skopeo_redacted login --authfile "$AUTH_FILE" --username AWS --password-stdin "$REGISTRY_HOST" >/dev/null; then
    redact <"$WORK/token.err" | sed 's/^/  /' >&2
    echo "login to ECR failed: may the role call ecr:GetAuthorizationToken (bootstrap stack)?" >&2
    exit 2
fi

# By digest, so the source is one image manifest and not the index: no
# platform choice is left to skopeo, and --all or --multi-arch would have
# nothing to add. --preserve-digests makes the copy fail if the manifest
# would have to be rewritten on the way.
copy_start=$SECONDS
if ! skopeo_redacted copy --dest-authfile "$AUTH_FILE" --preserve-digests --retry-times 3 \
    "${SOURCE}@${SOURCE_DIGEST}" "docker://${REPO_URL}:${TAG}"; then
    echo "the copy failed after $((SECONDS - copy_start)) s (Docker Hub's anonymous rate limit, or the role's push actions)" >&2
    summary "copy failed" "none"
    exit 1
fi
copy_seconds=$((SECONDS - copy_start))

# --- 5. Read it back ------------------------------------------------------

if ! copied=$(ecr_digest); then
    echo "the copy ended without an error, but the tag's digest could not be read back from the repository: not verified" >&2
    summary "copied, NOT verified: the digest could not be read back" "not read"
    exit 1
fi
if [[ -z "$copied" ]]; then
    echo "the copy ended without an error, but the repository does not have the tag: not verified" >&2
    summary "copied, NOT verified: the tag is not in the repository" "none"
    exit 1
fi
echo "ECR digest: $copied"
if [[ "$copied" != "$SOURCE_DIGEST" ]]; then
    echo "the digest in ECR is not Docker Hub's: do not run from this repository" >&2
    summary "DIGESTS DIFFER: do not run from this repository" "$copied"
    exit 1
fi
echo "Copied in ${copy_seconds} s (${SECONDS} s in all); the two digests are equal."
summary "copied in ${copy_seconds} s (${SECONDS} s in all), digests equal" "$copied"
