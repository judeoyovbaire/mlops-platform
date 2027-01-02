#!/bin/bash
set -euo pipefail

# MLOps Platform - AWS Infrastructure Destroy Script
# Handles cleanup of resources that can cause terraform destroy issues:
# Kyverno webhooks, Karpenter nodes/instance profiles, CloudWatch log groups

# Source common functions
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
source "${SCRIPT_DIR}/common/common.sh"

TF_DIR="${PROJECT_ROOT}/infrastructure/terraform/environments/aws/dev"

# Default configuration
DEFAULT_CLUSTER_NAME="mlops-platform-dev"
DEFAULT_AWS_REGION="eu-west-1"

# Remove the throwaway kubeconfig, and never stop without saying so. Under
# `set -e` a failed command that nothing handles ends the script with no
# message; on 2026-12-31 a rerun stopped that way after the banner.
# FINISHED is set only where the script means to end. Without it an exit
# status of 0 is not believed: macOS /bin/bash 3.2 reports 0 to an EXIT trap
# after an unbound-variable abort.
TMP_KUBECONFIG=""
FINISHED=0
on_exit() {
    local rc=$?
    if [[ -n "${TMP_KUBECONFIG}" ]]; then
        rm -f "${TMP_KUBECONFIG}" || true
    fi
    if [[ "${rc}" -eq 0 && "${FINISHED}" != "1" ]]; then
        rc=1
    fi
    if [[ "${rc}" -ne 0 ]]; then
        print_error "destroy-aws.sh stopped with exit ${rc}. Nothing after the last line above ran." || true
    fi
    exit "${rc}"
}
trap on_exit EXIT

# Get cluster configuration
get_cluster_config() {
    cd "${TF_DIR}"

    # Read the cluster from the state's outputs where they exist. Once a
    # destroy has removed them (a rerun after one that stopped part-way),
    # `terraform output` warns, exits 0 and prints nothing, and grep finds no
    # match. Neither lookup may end the script: CLUSTER_NAME and AWS_REGION
    # from the environment apply next, then the defaults. The sweep and the
    # verification look only where these point, so a stack deployed under
    # another name or region needs them set for a rerun.
    local name region
    name=$(terraform output -raw cluster_name 2>/dev/null || true)
    region=$(terraform output -raw configure_kubectl 2>/dev/null \
        | grep -oE -- '--region [a-z0-9-]+' | awk '{print $2}' || true)
    if [[ -z "${name}" || -z "${region}" ]]; then
        print_warning "Cluster name or region not readable from the state's outputs;"
        print_warning "using CLUSTER_NAME and AWS_REGION from the environment, or the defaults"
    fi
    CLUSTER_NAME=${name:-${CLUSTER_NAME:-$DEFAULT_CLUSTER_NAME}}
    AWS_REGION=${region:-${AWS_REGION:-$DEFAULT_AWS_REGION}}

    export CLUSTER_NAME AWS_REGION

    # Pin every kubectl call in this script to THIS cluster via a throwaway
    # kubeconfig. The cleanup deletes all ClusterPolicies and webhooks; running
    # it against whatever context happened to be current could hit another
    # cluster. If the cluster is gone, kubectl simply fails and cleanup skips.
    TMP_KUBECONFIG="$(mktemp)"
    KUBECONFIG="${TMP_KUBECONFIG}"
    export KUBECONFIG
    aws eks update-kubeconfig --region "${AWS_REGION}" --name "${CLUSTER_NAME}" \
        --kubeconfig "${KUBECONFIG}" >/dev/null 2>&1 \
        || print_warning "Could not fetch kubeconfig for ${CLUSTER_NAME}; Kubernetes cleanup will be skipped"
}

# Count the resources in the dev state, or print "unknown" if terraform
# cannot read it. Never derive a count from terraform's error output.
state_count() {
    local out
    if out=$(cd "${TF_DIR}" && terraform state list 2>/dev/null); then
        grep -c . <<<"$out" || true
    else
        echo "unknown"
    fi
}

# Stop before Phase 1 changes anything if the destroy cannot succeed. On
# 2026-11-01 the SSO token expired: the AWS CLI kept working on cached role
# credentials, so Phase 1 stripped Kyverno and the ArgoCD baseline, then
# terraform failed on credentials and the cluster ran overnight.
preflight_checks() {
    echo ""
    echo -e "${CYAN}Preflight${NC}"
    echo "========================================"

    cd "${TF_DIR}"

    # terraform uses the AWS SDK credential chain, not the CLI's cache, so
    # this is the check that catches an expired SSO token.
    local state_out
    if ! state_out=$(terraform state list 2>&1); then
        print_error "terraform cannot read the state:"
        tail -5 <<<"$state_out" >&2
        print_error "Refresh credentials (aws sso login), or attach the backend"
        print_error "(docs/runbooks/teardown.md), and re-run. Nothing was changed."
        exit 1
    fi
    STATE_COUNT=$(grep -c . <<<"$state_out" || true)
    print_info "Terraform state: ${STATE_COUNT} entries"

    # Only a definite "not found" may skip the API check; a throttle or
    # network error must not let a doomed teardown through.
    local describe_err
    if describe_err=$(aws eks describe-cluster --name "${CLUSTER_NAME}" \
            --region "${AWS_REGION}" 2>&1 >/dev/null); then
        if [[ "${STATE_COUNT}" -eq 0 ]]; then
            print_error "Cluster ${CLUSTER_NAME} exists but the state is empty: the backend is"
            print_error "not attached. Re-initialize (docs/runbooks/teardown.md) and re-run."
            exit 1
        fi
        # Helm and Kubernetes destroys, and Karpenter draining its own nodes,
        # need the API. Without it, Karpenter instances outlive the cluster.
        # An authenticated read, not /readyz, which anonymous users may call.
        local api_err
        if [[ "${SKIP_API_PREFLIGHT:-}" == "1" ]]; then
            print_warning "SKIP_API_PREFLIGHT=1: not checking the cluster API"
        elif ! api_err=$(kubectl get namespaces --request-timeout=20s -o name 2>&1 >/dev/null); then
            print_error "Cluster ${CLUSTER_NAME} exists but the API refused or dropped the request:"
            tail -3 <<<"$api_err" >&2
            print_error "\"connection reset\" means a proxy client on this machine; Unauthorized means no access entry."
            print_error "Fix access and re-run, or set SKIP_API_PREFLIGHT=1 if no Kubernetes"
            print_error "resources remain in state. Nothing was changed."
            exit 1
        else
            print_status "Cluster API reachable"
        fi
    elif grep -q ResourceNotFoundException <<<"$describe_err"; then
        print_info "Cluster ${CLUSTER_NAME} not found; continuing for the remaining resources"
    else
        print_error "Could not check for cluster ${CLUSTER_NAME}:"
        tail -3 <<<"$describe_err" >&2
        print_error "Re-run once the AWS CLI works. Nothing was changed."
        exit 1
    fi
}

# Pre-destroy cleanup to handle stuck Kubernetes resources
pre_destroy_cleanup() {
    echo ""
    echo -e "${CYAN}Phase 1: Kubernetes Resource Cleanup${NC}"
    echo "========================================"

    # Check if cluster is accessible
    if ! kubectl cluster-info &>/dev/null; then
        print_warning "Cluster not accessible, skipping Kubernetes cleanup"
        return 0
    fi

    # 0. Stop ArgoCD reconciling the baseline (ADR-017: ArgoCD owns
    # infrastructure/kubernetes/). With self-heal on it would recreate the
    # Kyverno policies deleted below. Remove the finalizer first so deleting
    # the Application orphans its resources instead of cascading through
    # Kyverno's own webhooks; namespace deletion cleans them up later.
    if kubectl -n argocd get application platform-baseline &>/dev/null; then
        print_info "Detaching ArgoCD platform-baseline (no cascade)..."
        kubectl -n argocd patch application platform-baseline --type merge \
            -p '{"spec":{"syncPolicy":null},"metadata":{"finalizers":null}}' 2>/dev/null || true
        kubectl -n argocd delete application platform-baseline --wait=false --ignore-not-found 2>/dev/null || true
    fi

    # 1. Delete Kyverno webhooks first (they can block their own deletion)
    print_info "Removing Kyverno webhooks..."
    kubectl delete validatingwebhookconfiguration -l app.kubernetes.io/instance=kyverno --ignore-not-found 2>/dev/null || true
    kubectl delete mutatingwebhookconfiguration -l app.kubernetes.io/instance=kyverno --ignore-not-found 2>/dev/null || true
    # Also try by name pattern
    kubectl delete validatingwebhookconfiguration kyverno-policy-validating-webhook-cfg kyverno-resource-validating-webhook-cfg --ignore-not-found 2>/dev/null || true
    kubectl delete mutatingwebhookconfiguration kyverno-policy-mutating-webhook-cfg kyverno-resource-mutating-webhook-cfg --ignore-not-found 2>/dev/null || true

    # 2. Delete Kyverno ClusterPolicies (they create generated resources)
    print_info "Removing Kyverno policies..."
    kubectl delete clusterpolicies --all --ignore-not-found 2>/dev/null || true
    kubectl delete policyexceptions --all -A --ignore-not-found 2>/dev/null || true

    # 3. Force delete Kyverno namespace if stuck
    if kubectl get namespace kyverno &>/dev/null; then
        print_info "Removing Kyverno namespace..."
        kubectl delete namespace kyverno --wait=false --ignore-not-found 2>/dev/null || true
        sleep 2
        # Remove finalizers if stuck
        kubectl patch namespace kyverno -p '{"metadata":{"finalizers":null}}' --type=merge 2>/dev/null || true
    fi

    # 3b. Delete KEDA ScaledObjects while the operator still runs: each
    # carries finalizer.keda.sh, and terraform removes the operator and the
    # CRD together, which would leave them (and the mlops namespace) stuck.
    if kubectl get crd scaledobjects.keda.sh >/dev/null 2>&1; then
        print_info "Removing KEDA ScaledObjects..."
        kubectl delete scaledobjects --all -A --timeout=60s 2>/dev/null || true
        for so in $(kubectl get scaledobjects -A --no-headers 2>/dev/null | awk '{print $1"/"$2}'); do
            kubectl patch scaledobject "${so#*/}" -n "${so%/*}" --type=merge \
                -p '{"metadata":{"finalizers":null}}' 2>/dev/null || true
        done
        # Nothing reads external metrics once the ScaledObjects are gone, and
        # an aggregated API whose pod has left (step 5 removes the Karpenter
        # nodes) fails discovery, which stalls every namespace deletion until
        # the release is uninstalled.
        kubectl delete apiservice v1beta1.external.metrics.k8s.io --ignore-not-found 2>/dev/null || true
    fi

    # 4. Delete KServe InferenceServices outright (finalizers first). Only
    # patching finalizers is not enough: a CI deploy dispatched after this
    # phase recreated the InferenceService, its controller was uninstalled
    # mid-destroy, and the orphaned finalizer wedged the mlops namespace
    # for the whole terraform run (July teardown). Deleting now, while the
    # controller still exists, lets finalizer processing complete cleanly -
    # and the runbook requires CI dispatches to be halted before starting.
    print_info "Removing KServe InferenceServices..."
    for ns in $(kubectl get inferenceservices -A --no-headers 2>/dev/null | awk '{print $1}' | sort -u); do
        for isvc in $(kubectl get inferenceservices -n "$ns" --no-headers 2>/dev/null | awk '{print $1}'); do
            kubectl patch inferenceservice "$isvc" -n "$ns" --type=json \
                -p='[{"op":"remove","path":"/metadata/finalizers"}]' 2>/dev/null || true
            kubectl delete inferenceservice "$isvc" -n "$ns" --wait=false --ignore-not-found 2>/dev/null || true
        done
    done

    # 5. Clean up Karpenter resources (prevents orphaned nodes)
    print_info "Removing Karpenter resources..."
    kubectl delete nodeclaims --all --ignore-not-found 2>/dev/null || true
    kubectl delete nodepools --all --ignore-not-found 2>/dev/null || true
    kubectl delete ec2nodeclasses --all --ignore-not-found 2>/dev/null || true

    # Give resources time to clean up
    print_info "Waiting for resources to terminate..."
    sleep 10

    print_status "Kubernetes cleanup complete"
}

# Unwedge namespaces stuck Terminating on orphaned finalizers before a
# terraform retry - by then controllers are gone and nothing else will.
clear_stuck_namespaces() {
    kubectl cluster-info &>/dev/null || return 0

    STUCK=$(kubectl get namespaces --no-headers 2>/dev/null | awk '$2=="Terminating"{print $1}')
    for ns in $STUCK; do
        print_info "Namespace $ns stuck Terminating - clearing resource finalizers"
        for isvc in $(kubectl get inferenceservices -n "$ns" --no-headers 2>/dev/null | awk '{print $1}'); do
            kubectl patch inferenceservice "$isvc" -n "$ns" --type=json \
                -p='[{"op":"remove","path":"/metadata/finalizers"}]' 2>/dev/null || true
        done
        # finalizer.keda.sh, with the operator already uninstalled
        for so in $(kubectl get scaledobjects -n "$ns" --no-headers 2>/dev/null | awk '{print $1}'); do
            kubectl patch scaledobject "$so" -n "$ns" --type=merge \
                -p '{"metadata":{"finalizers":null}}' 2>/dev/null || true
        done
    done
}

# Run terraform destroy
terraform_destroy() {
    echo ""
    echo -e "${CYAN}Phase 2: Terraform Destroy${NC}"
    echo "========================================"

    cd "${TF_DIR}"

    print_info "Running terraform destroy..."

    # Run terraform destroy with auto-approve
    if terraform destroy -auto-approve; then
        print_status "Terraform destroy completed successfully"
        return 0
    else
        print_warning "Terraform destroy encountered errors"
        return 1
    fi
}

# Post-destroy cleanup for orphaned AWS resources
post_destroy_cleanup() {
    echo ""
    echo -e "${CYAN}Phase 3: AWS Orphaned Resource Cleanup${NC}"
    echo "========================================"

    # 1. Delete orphaned Karpenter instance profiles
    print_info "Cleaning up Karpenter instance profiles..."
    PROFILES=$(aws iam list-instance-profiles \
        --query "InstanceProfiles[?contains(InstanceProfileName, '${CLUSTER_NAME}')].InstanceProfileName" \
        --output text 2>/dev/null)

    for profile in $PROFILES; do
        if [[ -n "$profile" && "$profile" != "None" ]]; then
            print_info "  Deleting: $profile"
            # Remove role from instance profile first
            ROLES=$(aws iam get-instance-profile --instance-profile-name "$profile" \
                --query 'InstanceProfile.Roles[*].RoleName' --output text 2>/dev/null)
            for role in $ROLES; do
                if [[ -n "$role" && "$role" != "None" ]]; then
                    aws iam remove-role-from-instance-profile \
                        --instance-profile-name "$profile" \
                        --role-name "$role" 2>/dev/null || true
                fi
            done
            aws iam delete-instance-profile --instance-profile-name "$profile" 2>/dev/null || true
        fi
    done

    # 2. Delete CloudWatch log groups (prevents "already exists" on
    # reinstall). vpc-flow-logs is included explicitly: in-flight flow-log
    # delivery re-creates its group AFTER terraform deletes it - the July 13
    # rebuild collided on exactly that orphan.
    print_info "Cleaning up CloudWatch log groups..."
    for lg in "/aws/eks/${CLUSTER_NAME}/cluster" "/aws/vpc-flow-logs/${CLUSTER_NAME}"; do
        if aws logs delete-log-group \
            --log-group-name "$lg" \
            --region "${AWS_REGION}" 2>/dev/null; then
            print_status "  Deleted: $lg"
        else
            print_info "  Already gone: $lg"
        fi
    done

    # 3. Terminate any orphaned EC2 instances from Karpenter
    print_info "Checking for orphaned EC2 instances..."
    ORPHANED_INSTANCES=$(aws ec2 describe-instances \
        --filters "Name=tag:kubernetes.io/cluster/${CLUSTER_NAME},Values=owned" \
                  "Name=instance-state-name,Values=running,pending,stopping" \
        --query 'Reservations[*].Instances[*].InstanceId' \
        --output text \
        --region "${AWS_REGION}" 2>/dev/null)

    if [[ -n "$ORPHANED_INSTANCES" && "$ORPHANED_INSTANCES" != "None" ]]; then
        print_info "  Terminating: $ORPHANED_INSTANCES"
        aws ec2 terminate-instances \
            --instance-ids $ORPHANED_INSTANCES \
            --region "${AWS_REGION}" 2>/dev/null || true

        # Wait for instances to terminate
        print_info "  Waiting for instances to terminate..."
        aws ec2 wait instance-terminated \
            --instance-ids $ORPHANED_INSTANCES \
            --region "${AWS_REGION}" 2>/dev/null || true
    else
        print_info "  No orphaned instances found"
    fi

    # 4. Clean up any dangling ENIs (can block VPC/subnet deletion)
    print_info "Checking for dangling network interfaces..."
    ENIS=$(aws ec2 describe-network-interfaces \
        --filters "Name=tag:kubernetes.io/cluster/${CLUSTER_NAME},Values=owned" \
                  "Name=status,Values=available" \
        --query 'NetworkInterfaces[*].NetworkInterfaceId' \
        --output text \
        --region "${AWS_REGION}" 2>/dev/null)

    for eni in $ENIS; do
        if [[ -n "$eni" && "$eni" != "None" ]]; then
            print_info "  Deleting ENI: $eni"
            aws ec2 delete-network-interface \
                --network-interface-id "$eni" \
                --region "${AWS_REGION}" 2>/dev/null || true
        fi
    done

    # 5. Delete orphaned EBS volumes from PVCs (the CSI driver's volumes
    # survive cluster deletion when the cluster goes before the PVCs -
    # July left three volumes billing quietly)
    print_info "Checking for orphaned EBS volumes..."
    VOLUMES=$(aws ec2 describe-volumes \
        --filters "Name=status,Values=available" \
                  "Name=tag:KubernetesCluster,Values=${CLUSTER_NAME}" \
        --query 'Volumes[*].VolumeId' \
        --output text \
        --region "${AWS_REGION}" 2>/dev/null)
    VOLUMES="$VOLUMES $(aws ec2 describe-volumes \
        --filters "Name=status,Values=available" \
                  "Name=tag-key,Values=kubernetes.io/cluster/${CLUSTER_NAME}" \
        --query 'Volumes[*].VolumeId' \
        --output text \
        --region "${AWS_REGION}" 2>/dev/null)"

    for vol in $(echo "$VOLUMES" | tr ' ' '\n' | sort -u); do
        if [[ -n "$vol" && "$vol" != "None" ]]; then
            print_info "  Deleting volume: $vol"
            aws ec2 delete-volume --volume-id "$vol" \
                --region "${AWS_REGION}" 2>/dev/null || true
        fi
    done

    # 6. Force-delete cluster secrets still in their recovery window.
    # recovery_window_in_days=0 in dev Terraform handles the common case;
    # this sweeps stragglers (e.g. stacks created before that change).
    print_info "Checking for soft-deleted Secrets Manager entries..."
    SECRETS=$(aws secretsmanager list-secrets \
        --include-planned-deletion \
        --region "${AWS_REGION}" \
        --query "SecretList[?starts_with(Name, '${CLUSTER_NAME}/')].Name" \
        --output text 2>/dev/null)

    for secret in $SECRETS; do
        if [[ -n "$secret" && "$secret" != "None" ]]; then  # pragma: allowlist secret
            print_info "  Force-deleting secret: $secret"
            aws secretsmanager delete-secret --secret-id "$secret" \
                --force-delete-without-recovery \
                --region "${AWS_REGION}" 2>/dev/null || true
        fi
    done

    print_status "AWS cleanup complete"
}

# Verify cleanup
verify_cleanup() {
    echo ""
    echo -e "${CYAN}Phase 4: Verification${NC}"
    echo "========================================"

    print_info "Verifying cleanup..."

    # Check for remaining resources
    local issues=0

    # Check EKS cluster
    if aws eks describe-cluster --name "${CLUSTER_NAME}" --region "${AWS_REGION}" &>/dev/null; then
        print_error "EKS cluster still exists: ${CLUSTER_NAME}"
        issues=$((issues + 1))
    else
        print_status "EKS cluster deleted"
    fi

    # Check for instance profiles
    REMAINING_PROFILES=$(aws iam list-instance-profiles \
        --query "InstanceProfiles[?contains(InstanceProfileName, '${CLUSTER_NAME}')].InstanceProfileName" \
        --output text 2>/dev/null)
    if [[ -n "$REMAINING_PROFILES" && "$REMAINING_PROFILES" != "None" ]]; then
        print_warning "Remaining instance profiles: $REMAINING_PROFILES"
        issues=$((issues + 1))
    else
        print_status "No orphaned instance profiles"
    fi

    # Check for running instances
    REMAINING_INSTANCES=$(aws ec2 describe-instances \
        --filters "Name=tag:kubernetes.io/cluster/${CLUSTER_NAME},Values=owned" \
                  "Name=instance-state-name,Values=running,pending" \
        --query 'Reservations[*].Instances[*].InstanceId' \
        --output text \
        --region "${AWS_REGION}" 2>/dev/null)
    if [[ -n "$REMAINING_INSTANCES" && "$REMAINING_INSTANCES" != "None" ]]; then
        print_warning "Remaining instances: $REMAINING_INSTANCES"
        issues=$((issues + 1))
    else
        print_status "No orphaned EC2 instances"
    fi

    # Check log groups (both prefixes - flow-log delivery re-creates its
    # group after terraform destroy)
    REMAINING_LGS=""
    for lg_prefix in "/aws/eks/${CLUSTER_NAME}" "/aws/vpc-flow-logs/${CLUSTER_NAME}"; do
        FOUND=$(aws logs describe-log-groups \
            --log-group-name-prefix "$lg_prefix" \
            --region "${AWS_REGION}" \
            --query 'logGroups[0].logGroupName' \
            --output text 2>/dev/null)
        [[ -n "$FOUND" && "$FOUND" != "None" ]] && REMAINING_LGS="$REMAINING_LGS $FOUND"
    done
    if [[ -n "$REMAINING_LGS" ]]; then
        print_warning "CloudWatch log groups still exist:$REMAINING_LGS"
        issues=$((issues + 1))
    else
        print_status "CloudWatch log groups deleted"
    fi

    # Check the Karpenter interruption queue and EventBridge rules
    # (modules/eks/karpenter.tf). Free when orphaned, but they would make
    # the next apply fail on a name clash.
    # get-queue-url exits nonzero when the queue is gone, which is the good
    # case; without `|| true` set -e ended the script here, before the
    # remaining checks (2026-11-29 teardown, exit 254).
    REMAINING_QUEUE=$(aws sqs get-queue-url \
        --queue-name "${CLUSTER_NAME}-karpenter-interruption" \
        --region "${AWS_REGION}" \
        --query 'QueueUrl' --output text 2>/dev/null || true)
    REMAINING_RULES=$(aws events list-rules \
        --name-prefix "${CLUSTER_NAME}-karpenter-" \
        --region "${AWS_REGION}" \
        --query 'Rules[*].Name' --output text 2>/dev/null)
    if [[ -n "$REMAINING_QUEUE" && "$REMAINING_QUEUE" != "None" ]] || \
       [[ -n "$REMAINING_RULES" && "$REMAINING_RULES" != "None" ]]; then
        print_warning "Karpenter interruption resources remain: ${REMAINING_QUEUE} ${REMAINING_RULES}"
        issues=$((issues + 1))
    else
        print_status "No Karpenter interruption queue or rules remain"
    fi

    # Check for cluster S3 buckets (force_destroy should have emptied them)
    REMAINING_BUCKETS=$(aws s3api list-buckets \
        --query "Buckets[?starts_with(Name, '${CLUSTER_NAME}-')].Name" \
        --output text 2>/dev/null)
    if [[ -n "$REMAINING_BUCKETS" && "$REMAINING_BUCKETS" != "None" ]]; then
        print_warning "Remaining S3 buckets: $REMAINING_BUCKETS"
        issues=$((issues + 1))
    else
        print_status "No cluster S3 buckets remain"
    fi

    # Check for orphaned EBS volumes
    REMAINING_VOLUMES=$(aws ec2 describe-volumes \
        --filters "Name=status,Values=available" \
                  "Name=tag:KubernetesCluster,Values=${CLUSTER_NAME}" \
        --query 'Volumes[*].VolumeId' \
        --output text \
        --region "${AWS_REGION}" 2>/dev/null)
    if [[ -n "$REMAINING_VOLUMES" && "$REMAINING_VOLUMES" != "None" ]]; then
        print_warning "Remaining EBS volumes: $REMAINING_VOLUMES"
        issues=$((issues + 1))
    else
        print_status "No orphaned EBS volumes"
    fi

    # Check for cluster secrets (including soft-deleted)
    REMAINING_SECRETS=$(aws secretsmanager list-secrets \
        --include-planned-deletion \
        --region "${AWS_REGION}" \
        --query "SecretList[?starts_with(Name, '${CLUSTER_NAME}/')].Name" \
        --output text 2>/dev/null)
    if [[ -n "$REMAINING_SECRETS" && "$REMAINING_SECRETS" != "None" ]]; then
        print_warning "Remaining secrets: $REMAINING_SECRETS"
        issues=$((issues + 1))
    else
        print_status "No cluster secrets remain"
    fi

    # Check for the session ECR repository (ADR-023, created only by a
    # deploy with session_image=true; not yet seen on an account). Terraform
    # deletes it with its images; one left behind is billed for what it
    # stores. Read-only: it lists and filters, so a repository that is gone
    # is an empty answer with exit 0, and a non-zero exit is a real failure
    # to read (a role without ecr:DescribeRepositories), which is reported
    # and not taken for "gone".
    if REMAINING_REPOSITORIES=$(aws ecr describe-repositories \
        --region "${AWS_REGION}" \
        --query "repositories[?repositoryName=='${CLUSTER_NAME}/vllm/vllm-openai'].repositoryName" \
        --output text 2>/dev/null); then
        if [[ -n "$REMAINING_REPOSITORIES" && "$REMAINING_REPOSITORIES" != "None" ]]; then
            print_warning "Remaining ECR repository: $REMAINING_REPOSITORIES"
            issues=$((issues + 1))
        else
            print_status "No session ECR repository remains"
        fi
    else
        print_warning "Could not list ECR repositories; check for ${CLUSTER_NAME}/vllm/vllm-openai by hand"
        issues=$((issues + 1))
    fi

    echo ""
    if [[ $issues -eq 0 ]]; then
        print_status "All resources cleaned up successfully!"
    else
        print_warning "$issues issue(s) found - manual cleanup may be required"
    fi

    return $issues
}

# Main destroy function
main() {
    echo ""
    echo -e "${RED}========================================${NC}"
    echo -e "${RED}  GPU Inference Platform - Infrastructure Destroy${NC}"
    echo -e "${RED}========================================${NC}"
    echo ""

    # Check for --force flag
    FORCE=false
    if [[ "${1:-}" == "--force" || "${1:-}" == "-f" ]]; then
        FORCE=true
    fi

    print_warning "This will delete ALL resources including:"
    echo "  - EKS cluster and all workloads"
    echo "  - S3 buckets (Loki logs, Tempo traces, staged model weights)"
    echo "  - The session ECR repository and its images, if the deploy created one"
    echo "  - VPC and networking"
    echo "  - CloudWatch log groups"
    echo ""
    print_warning "BEFORE destroying: cancel in-flight CI dispatches (deploy-infra)."
    print_warning "A deploy racing the teardown recreates resources"
    print_warning "mid-destroy - a July run recreated an InferenceService whose"
    print_warning "orphaned finalizer wedged its namespace for the whole destroy."
    echo ""

    # Best-effort check for racing CI runs (needs gh CLI + repo auth)
    if command -v gh &>/dev/null; then
        ACTIVE_RUNS=$(gh run list --workflow=ci-cd.yaml \
            --status in_progress --json databaseId --jq 'length' 2>/dev/null || echo 0)
        if [[ "${ACTIVE_RUNS:-0}" != "0" ]]; then
            print_warning "${ACTIVE_RUNS} ci-cd run(s) currently in progress!"
            print_warning "Cancel them first: gh run list --workflow=ci-cd.yaml --status in_progress"
            if [[ "$FORCE" != true ]]; then
                read -p "Continue anyway? (yes/no): " -r
                echo
                [[ $REPLY == "yes" ]] || { print_info "Destroy cancelled"; FINISHED=1; exit 0; }
            fi
        fi
    fi

    if [[ "$FORCE" != true ]]; then
        read -p "Are you sure you want to destroy? (yes/no): " -r
        echo
        if [[ ! $REPLY == "yes" ]]; then
            print_info "Destroy cancelled"
            FINISHED=1
            exit 0
        fi
    fi

    # Get cluster configuration
    get_cluster_config
    print_info "Cluster: ${CLUSTER_NAME}"
    print_info "Region: ${AWS_REGION}"
    echo ""

    # Run all cleanup phases
    preflight_checks
    pre_destroy_cleanup

    # Run terraform destroy (retry once if it fails)
    if ! terraform_destroy; then
        print_warning "First terraform destroy failed, running additional cleanup..."
        clear_stuck_namespaces
        post_destroy_cleanup
        print_info "Retrying terraform destroy..."
        if ! terraform_destroy; then
            print_error "terraform destroy failed twice; resources left in state: $(state_count)"
            print_error "Fix the error above and re-run this script. The final orphan sweep"
            print_error "and verification are skipped (a sweep already ran before the retry)."
            exit 1
        fi
    fi

    post_destroy_cleanup
    verify_cleanup

    echo ""
    print_status "Destroy process complete!"
    print_info "Run 'kubectl config delete-context ${CLUSTER_NAME}' to clean up local kubeconfig"
    FINISHED=1
}

# Handle help
if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
    echo "Usage: $0 [--force]"
    echo ""
    echo "Destroys all MLOps platform AWS infrastructure with proper cleanup."
    echo ""
    echo "Options:"
    echo "  --force, -f   Skip confirmation prompt"
    echo "  --help, -h    Show this help message"
    echo ""
    echo "This script handles common destroy issues:"
    echo "  - Kyverno webhooks blocking deletion"
    echo "  - Karpenter orphaned instance profiles"
    echo "  - CloudWatch log groups (cause reinstall errors)"
    echo "  - Orphaned EC2 instances, ENIs, and PVC-created EBS volumes"
    echo "  - KServe finalizers wedging namespace deletion"
    echo "  - Soft-deleted Secrets Manager entries"
    echo ""
    echo "See docs/runbooks/teardown.md for the full procedure."
    FINISHED=1
    exit 0
fi

main "$@"
