# Architecture Decision Records

This directory contains Architecture Decision Records (ADRs) for this platform.

## What is an ADR?

An Architecture Decision Record captures an important architectural decision made along with its context and consequences. ADRs help teams understand why certain decisions were made and provide historical context for future maintainers.

## ADR Index

Three groups: the decisions behind the platform as it is today, the earlier
decisions that still hold, and the ones that were superseded and are kept for
the record.

### The inference platform (November 2026 onwards)

| ADR | Title | Status | Date |
|-----|-------|--------|------|
| [017](017-pivot-to-llm-inference-on-eks.md) | Pivot to LLM inference on EKS; descope multi-cloud and classic MLOps | Accepted | 2026-11 |
| [018](018-autoscale-vllm-on-requests-in-flight.md) | Scale vLLM on requests in flight per replica, with a hand-written KEDA ScaledObject | Accepted | 2026-11 |
| [019](019-weights-from-s3-against-a-pinned-manifest.md) | Serve model weights from S3 against a manifest digest pinned in git | Accepted for one service | 2026-12 |
| [020](020-route-allowlist-in-front-of-vllm.md) | A route allowlist in front of vLLM, with vLLM on loopback | Accepted | 2026-11 |
| [021](021-benchmark-method-and-its-limits.md) | Benchmark method: closed-loop sweeps, priced at the spot floor | Accepted | 2026-11 |
| [022](022-stage-weights-from-a-ci-runner.md) | Stage model weights from a CI runner | Proposed | 2027-01 |
| [023](023-session-ecr-copy-of-the-vllm-image.md) | A session copy of the vLLM image in ECR, to keep the pull off the NAT gateway | Proposed, not run | 2027-01 |

ADRs 018 to 021 were written on 2026-12-28 to record decisions already made;
the date is when the decision was made.

### Earlier decisions that still hold

These were written for the classic platform. The decision in each still
describes the repository, with three exceptions in the detail:

- **007** also chose an NGINX Ingress Controller for external traffic. There
  are no Ingress objects today; skipping the mesh stands.
- **014** stands for its verification approach only
  ([ADR-017](017-pivot-to-llm-inference-on-eks.md) removed the other two
  clouds it kept in CI).
- **015** speaks of two AWS environments. One is left; the shared module
  stands.

| ADR | Title | Status | Date |
|-----|-------|--------|------|
| [001](001-kserve-over-seldon.md) | Use KServe over Seldon Core for Model Serving | Accepted | 2024-01 |
| [002](002-karpenter-over-cluster-autoscaler.md) | Use Karpenter over Cluster Autoscaler | Accepted | 2024-01 |
| [003](003-rawdeployment-mode-kserve.md) | Use RawDeployment Mode for KServe | Accepted | 2024-01 |
| [005](005-oidc-authentication-over-static-credentials.md) | OIDC Authentication Over Static Credentials | Accepted | 2025-01 |
| [007](007-skip-service-mesh.md) | Skip Service Mesh | Accepted | 2026-02 |
| [008](008-supply-chain-security.md) | Supply Chain Security with Sigstore and SLSA | Accepted | 2026-05 |
| [010](010-terraform-over-opentofu.md) | Terraform Over OpenTofu | Accepted | 2026-05 |
| [011](011-uv-over-pip.md) | uv Over pip for Python Package Management | Accepted | 2026-05 |
| [014](014-aws-first-verification.md) | AWS-First Verification Strategy | Accepted | 2026-07 |
| [015](015-shared-aws-platform-module.md) | Shared aws-platform Module for the K8s Platform Layer | Accepted | 2026-07 |

### Superseded

| ADR | Title | Status | Date |
|-----|-------|--------|------|
| [004](004-multi-cloud-infrastructure-strategy.md) | Multi-Cloud Infrastructure Strategy | Superseded by 017 | 2025-01 |
| [006](006-argo-workflows-over-kubeflow-pipelines.md) | Argo Workflows Over Kubeflow Pipelines | Superseded by 017 (removed from `main`, at tag `classic-loop-final`) | 2025-01 |
| [009](009-progressive-delivery.md) | Argo Rollouts for Progressive Delivery | Superseded by 017 (removed from `main`, at tag `classic-loop-final`) | 2026-05 |
| [012](012-terragrunt-evaluation.md) | Evaluate Terragrunt for DRY Terraform Configuration | Superseded by 015 | 2026-05 |
| [013](013-descope-drift-triggered-retraining.md) | Descope Drift-Triggered Retraining | Superseded by 017 (removed from `main`, at tag `classic-loop-final`) | 2026-07 |
| [016](016-rawdeployment-canary-and-observability.md) | One canary mechanism and RawDeployment-native observability | Superseded by 017 (removed from `main`, at tag `classic-loop-final`) | 2026-07 |

## Creating a New ADR

1. Copy the template:
   ```bash
   cp docs/adr/template.md docs/adr/NNN-title.md
   ```

2. Fill in the sections following the template structure

3. Update the index in this README

4. Submit a PR for review

## ADR Lifecycle

- **Proposed**: Initial state, under discussion
- **Accepted**: Decision has been agreed upon
- **Deprecated**: Decision is no longer relevant
- **Superseded**: Replaced by a newer ADR
