#!/bin/bash
set -euo pipefail

# Spot capacity for the GPU pool, read before a burst session is dispatched.
#
# A deploy costs 0.5 to 0.65 USD per cluster-hour whether or not a GPU node
# ever arrives. On 2026-12-08 and 2026-12-22 none did: every g5.xlarge spot
# request failed with InsufficientCapacityError, and the spot placement score
# for g5.xlarge was 1 in all three zones the whole time. This script reads
# that score first and exits non-zero when it is under the threshold.
#
# The score (1 to 10) is AWS's estimate of how likely a spot request of this
# size is to succeed; it is not a guarantee, and it says nothing about
# on-demand capacity. AWS's own caveat (aws ec2 get-spot-placement-scores
# help): "We recommend that you specify at least three instance types. If you
# specify one or two instance types ... the returned placement score will
# always be low." The pool allows one type, so that is what is asked; a
# single type has scored 9 here (g4dn.xlarge, and g5.xlarge in eu-west-2, on
# 2026-12-22), but a middling score may understate the chance.
#
# The default threshold of 5 is a first guess: two sessions failed at 1, and
# no session that got nodes recorded its score. Treat 1 or 2 as a clear no
# and anything from 3 up to the threshold as a judgement; record the score in
# each session's evidence and adjust the threshold.
#
# The instance type and count default to what the Karpenter gpu-workloads
# pool can launch (modules/aws-platform/karpenter.tf: g5.xlarge only, two
# GPUs); tests/unit/test_gpu_capacity_check.py holds the two together.
#
# Usage:
#   AWS_PROFILE=mlops ./scripts/check-gpu-capacity.sh
#   ./scripts/check-gpu-capacity.sh --count 1 --min-score 3
#
# Exit codes: 0 the score meets the threshold, 1 it does not, 2 the score
# could not be read (credentials, or ec2:GetSpotPlacementScores not allowed)
# or the arguments are wrong.

REGION="${AWS_REGION:-eu-west-1}"
INSTANCE_TYPE="${GPU_INSTANCE_TYPE:-g5.xlarge}"
COUNT="${GPU_NODE_COUNT:-2}"
MIN_SCORE="${GPU_MIN_SCORE:-5}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --region|--instance-type|--count|--min-score)
            [[ $# -ge 2 ]] || { echo "$1 needs a value" >&2; exit 2; }
            case "$1" in
                --region) REGION="$2" ;;
                --instance-type) INSTANCE_TYPE="$2" ;;
                --count) COUNT="$2" ;;
                --min-score) MIN_SCORE="$2" ;;
            esac
            shift 2 ;;
        -h|--help) awk 'NR > 3 && /^#/ { sub(/^# ?/, ""); print; next } NR > 3 { exit }' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

for value in "$COUNT" "$MIN_SCORE"; do
    [[ "$value" =~ ^[0-9]+$ ]] || { echo "not a number: $value" >&2; exit 2; }
done
# Base 10 whatever the spelling: "08" is otherwise an invalid octal number,
# and a failed comparison must never read as a pass.
[[ ${#COUNT} -le 3 && ${#MIN_SCORE} -le 3 ]] || { echo "number too large" >&2; exit 2; }
COUNT=$((10#$COUNT))
MIN_SCORE=$((10#$MIN_SCORE))
(( MIN_SCORE >= 1 && MIN_SCORE <= 10 )) || { echo "--min-score must be 1 to 10, got $MIN_SCORE" >&2; exit 2; }
(( COUNT >= 1 )) || { echo "--count must be at least 1" >&2; exit 2; }

command -v aws >/dev/null || { echo "aws CLI not found" >&2; exit 2; }

scores() {
    aws ec2 get-spot-placement-scores --region "$REGION" --region-names "$REGION" \
        --instance-types "$INSTANCE_TYPE" --target-capacity "$COUNT" "$@" --output text
}

if ! region_score=$(scores --query 'SpotPlacementScores[0].Score'); then
    echo "could not read the spot placement score for $INSTANCE_TYPE in $REGION" >&2
    exit 2
fi
if [[ ! "$region_score" =~ ^[0-9]+$ ]]; then
    echo "no spot placement score for $INSTANCE_TYPE in $REGION (got '$region_score'): is the type offered there?" >&2
    exit 2
fi

echo "Spot placement score, $COUNT x $INSTANCE_TYPE, $REGION, $(date -u +%FT%TZ)"
echo "  region: $region_score (1 = unlikely, 10 = very likely)"
# Per zone, for the evidence file; the region score is the one compared.
if zone_scores=$(scores --single-availability-zone \
    --query 'SpotPlacementScores[].[AvailabilityZoneId,Score]' 2>/dev/null); then
    sort <<<"$zone_scores" | sed 's/^/  /'
else
    echo "  (per-zone scores not available)"
fi

# Pass only on an explicit yes; anything else is a no.
if (( 10#$region_score >= MIN_SCORE )); then
    echo "At or above the threshold of $MIN_SCORE."
    exit 0
fi
echo "BELOW the threshold of $MIN_SCORE: do not dispatch a GPU session now." >&2
exit 1
