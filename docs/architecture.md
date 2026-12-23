# Architecture

## Overview

An LLM inference platform on **AWS EKS** (ADR-017). Terraform builds the cluster and installs the controllers; ArgoCD syncs the policy, quota and monitoring baseline; vLLM runs on KServe on a Karpenter GPU spot pool. The cluster exists only during burst sessions and is torn down the same day, so nothing here is a long-running service.

What has run on a cluster and what has not:

- **Run (2026-11-29):** the three vLLM InferenceServices on g5.xlarge spot nodes, the benchmark in `examples/llm-inference/results/`, DCGM and vLLM metrics in Prometheus, the route allowlist in front of vLLM. Evidence: [`docs/evidence/session-2026-11-29/`](evidence/session-2026-11-29/README.md).
- **Prepared, not yet run:** KEDA autoscaling of the vLLM predictor, the generated LLM serving board as ArgoCD syncs it (the session's board was loaded by hand), Kyverno signature verification of the `llm-bench` image inside the cluster (the benchmark Jobs in `examples/llm-inference/bench-job.yaml` have not run yet), the pinned-revision admission rule (checked by the Kyverno CLI in CI only), and a deploy of this stack at all: every deploy so far included RDS, MLflow, the Argo controllers and the KServe ClusterServingRuntimes.
- **Not enforced by default:** NetworkPolicies (the VPC CNI network policy agent is behind the `enable_network_policy` flag, off until a session has proven it).

## System Architecture

```mermaid
flowchart TB
    subgraph CICD["GitHub Actions (OIDC, no static keys)"]
        CI[ci-cd: validate, plan, deploy-infra]
        BSP[build-sign-publish: llm-bench image]
    end

    Git[(Git: main)]
    GHCR[(GHCR)]

    subgraph AWS["AWS"]
        subgraph EKS["EKS cluster"]
            direction TB
            subgraph Controllers["Controllers (Helm, via Terraform)"]
                ArgoCD[ArgoCD]
                Karpenter[Karpenter]
                KServe[KServe controller]
                Kyverno[Kyverno]
                KEDA[KEDA]
                ESO[External Secrets]
            end
            Baseline["Baseline: Kyverno policies, NetworkPolicies,<br/>quotas, PDBs, scrape configs, alerts, dashboards"]
            subgraph GPU["Karpenter GPU pool (g5 spot, one A10G per node)"]
                VLLM["vLLM InferenceService<br/>nginx route allowlist + vLLM"]
                DCGM[DCGM exporter]
            end
            subgraph Obs["Observability"]
                Prometheus[Prometheus]
                Grafana[Grafana]
                Logs[Loki, Tempo, Alloy, OTel Collector]
                OpenCost[OpenCost]
            end
        end
        S3[(S3: Loki, Tempo)]
        SM[(Secrets Manager, SSM)]
    end

    CI -->|terraform apply| EKS
    BSP -->|signed image| GHCR
    Git -->|sync infrastructure/kubernetes| ArgoCD
    ArgoCD --> Baseline
    Karpenter -->|provisions| GPU
    KServe -->|reconciles| VLLM
    Kyverno -.->|admission| VLLM
    KEDA -.->|scales on in-flight requests| VLLM
    Prometheus -->|scrape| VLLM
    Prometheus -->|scrape| DCGM
    Grafana --> Prometheus
    Logs --> S3
    ESO --> SM
```

## Layers

| Layer | What it contains | Defined in |
|---|---|---|
| AWS | VPC, EKS, one managed node group, S3 buckets for Loki, Tempo and staged model weights, KMS key, IRSA roles, Karpenter IAM and interruption queue, VPC Flow Logs | `infrastructure/terraform/modules/eks` |
| Platform | Helm releases, namespaces, Karpenter NodePools, Kyverno policies, the ArgoCD Application | `infrastructure/terraform/modules/aws-platform` |
| Baseline | Governance and network policies, quotas, PDBs, scrape configs, alert rules, dashboards | `infrastructure/kubernetes`, synced by ArgoCD |
| Serving | vLLM InferenceServices, the KEDA ScaledObject, benchmark harness | `examples/llm-inference`, `scripts/benchmark` |

## Core Components

### 1. KServe

KServe reconciles each InferenceService into a Deployment and a Service. It runs in Standard mode (the current name for RawDeployment, which KServe still accepts as a deprecated alias): no Knative, no scale to zero for the InferenceService, and `canaryTrafficPercent` is ignored.

Only the CRD chart (`kserve-crd`) and the controller chart (`kserve-resources`) are installed. The ClusterServingRuntimes chart (`kserve-runtime-configs`) is not: the vLLM InferenceServices put their own container under `spec.predictor.containers` and select no runtime. An InferenceService that uses `spec.predictor.model.modelFormat` would find no runtime on this cluster.

KServe creates no Ingress (`disableIngressCreation`); endpoints are reached by port-forward or from inside the cluster.

### 2. LLM inference with vLLM

[`examples/llm-inference/kserve-vllm.yaml`](../examples/llm-inference/kserve-vllm.yaml) runs `vllm/vllm-openai:v0.32.0` in three configurations, each sized for one g5.xlarge (A10G 24 GB):

| InferenceService | Model | Precision |
|------------------|-------|-----------|
| `llm-qwen-bf16` | `Qwen/Qwen2.5-7B-Instruct` | bfloat16 |
| `llm-qwen-awq` | `Qwen/Qwen2.5-7B-Instruct-AWQ` | 4-bit AWQ |
| `llm-qwen-1p5b` | `Qwen/Qwen2.5-1.5B-Instruct` | bfloat16 |

All three are pinned to Hub commit SHAs (`--revision`, and the `mlops.io/hf-revision` annotation that an admission rule requires; the rule has not yet run on a cluster). vLLM listens on loopback; an nginx sidecar on the pod's serving port forwards only `/v1/` (API key checked by vLLM), `GET /health` and `GET /metrics`, because vLLM serves several other routes without a token. The pods use no IAM role: the weights are ungated and come from the Hugging Face Hub.

They are applied by hand during a session (`kubectl apply`), not synced by ArgoCD and not deployed by CI.

### 3. Karpenter and the node group

Karpenter provisions nodes for pending pods and removes them when they empty.

| NodePool | Instance types | Capacity | Taints |
|----------|---------------|----------|--------|
| `gpu-workloads` | g5.xlarge, g5.2xlarge, g5.4xlarge, one A10G each (expireAfter 4h, limit 2 GPUs) | spot only | `nvidia.com/gpu=true:NoSchedule` |
| `general-workloads` | m, c, r (large to 2xlarge) | on-demand and spot | none |

Spot interruption, rebalance and instance state-change events reach Karpenter through an SQS queue filled by EventBridge rules (`modules/eks/karpenter.tf`).

The NVIDIA device plugin (`modules/aws-platform/gpu.tf`) runs only on the GPU pool and exposes `nvidia.com/gpu`; the AMI brings the driver.

One managed node group (`modules/eks/main.tf`, sizes from `environments/aws/dev/eks.tf`): **general**, t3.large x3, on-demand. It runs the platform controllers.

The node group and the Karpenter EC2NodeClasses boot the same amazon-eks-ami release, pinned once in `environments/aws/dev/variables.tf` (`eks_ami_release`) and bumped by Renovate.

### 4. Autoscaling with KEDA (prepared, not yet run)

KEDA is installed by Terraform (`modules/aws-platform/autoscaling.tf`). [`examples/llm-inference/autoscaling.yaml`](../examples/llm-inference/autoscaling.yaml) holds a ScaledObject that scales `llm-qwen-1p5b` from one replica to two on requests in flight per replica, read from Prometheus. The second replica needs the GPU pool's second node.

This has not been run on a cluster. The manifests are checked by unit tests (`tests/unit/test_vllm_autoscaling.py`) and the procedure is in the burst-session runbook (JDH-400 checks). KEDA's tested Kubernetes range for this chart ends at 1.36; the cluster is 1.37.

### 5. GitOps with ArgoCD

Terraform installs the controllers with Helm. ArgoCD owns everything under `infrastructure/kubernetes/` through one Application, `platform-baseline`, with automated sync, prune and self-heal (ADR-017 decision 6). Terraform applies that Application and blocks until ArgoCD reports it Synced and Healthy (`modules/aws-platform/gitops-baseline.tf`). The Application tracks `main`.

### 6. External Secrets

The External Secrets Operator and a `ClusterSecretStore` (`aws-sm`, Secrets Manager) are installed. Two ExternalSecrets exist, both off by default: the Alertmanager Slack webhook and the Grafana Cloud remote-write credentials. On a default deploy the operator syncs nothing. See [secrets management](secrets-management.md).

## Infrastructure

### Terraform structure

```
infrastructure/terraform/
├── bootstrap/aws/         # State bucket, its KMS key, GitHub OIDC provider and CI role
├── environments/aws/dev/  # Root module
│   ├── eks.tf             # modules/eks instantiation
│   ├── platform.tf        # modules/aws-platform instantiation
│   ├── secrets.tf         # Grafana password, optional Slack secret, SSM cluster params
│   └── providers.tf       # AWS, Kubernetes, Helm, kubectl providers
├── modules/eks/           # AWS layer
│   ├── main.tf            # VPC, EKS cluster, managed node group
│   ├── storage.tf         # S3 buckets for Loki, Tempo and staged model weights
│   ├── iam.tf             # IRSA roles (EBS CSI, Loki, Tempo, model weights)
│   ├── karpenter.tf       # Karpenter controller and node IAM, interruption queue
│   └── kms.tf, vpc-flow-logs.tf
└── modules/aws-platform/  # Kubernetes layer (ADR-015)
    ├── helm-core.tf       # cert-manager, ArgoCD, KServe
    ├── karpenter.tf       # Karpenter release, NodePools, EC2NodeClasses
    ├── gpu.tf, gpu-monitoring.tf   # NVIDIA device plugin, DCGM exporter
    ├── autoscaling.tf     # KEDA
    ├── monitoring.tf      # Prometheus stack, Loki, Tempo, OTel Collector, Alloy
    ├── cost-observability.tf       # OpenCost
    ├── external-secrets.tf, kyverno.tf, namespaces.tf, storage.tf
    └── gitops-baseline.tf # the platform-baseline Application and the health wait
```

Module reference: [`modules/eks/README.md`](../infrastructure/terraform/modules/eks/README.md).

**AWS resources created:**

- VPC with public and private subnets across 3 AZs, one NAT gateway
- EKS cluster with one managed node group
- S3 buckets for Loki logs, Tempo traces and staged model weights (SSE-KMS)
- One KMS key for S3 and the flow-log group
- IAM roles with IRSA (full mapping: [IRSA access matrix](irsa-access-matrix.md))
- SQS queue and EventBridge rules for Karpenter interruption handling
- VPC Flow Logs to CloudWatch
- No load balancer and no load balancer controller: nothing creates an Ingress or a Service of type LoadBalancer

There is no database and no backup plan.

The EKS API endpoint is public (`0.0.0.0/0`, IAM-authenticated) because CI runs on GitHub-hosted runners (`environments/aws/dev/variables.tf`). No platform service has a public endpoint.

### Helm releases (via Terraform)

| Component | Chart | Namespace |
|---|---|---|
| cert-manager | jetstack/cert-manager | cert-manager |
| ArgoCD | argo/argo-cd | argocd |
| KServe CRDs | kserve/kserve-crd | kserve |
| KServe controller | kserve/kserve-resources | kserve |
| Karpenter | karpenter/karpenter | karpenter |
| NVIDIA device plugin | nvidia/nvidia-device-plugin | kube-system |
| KEDA | kedacore/keda | keda |
| Kyverno | kyverno/kyverno | kyverno |
| External Secrets | external-secrets/external-secrets | external-secrets |
| Prometheus stack | prometheus-community/kube-prometheus-stack | monitoring |
| DCGM exporter | dcgm-exporter/dcgm-exporter | monitoring |
| Loki | grafana/loki | monitoring |
| Tempo | grafana-community/tempo | monitoring |
| OpenTelemetry Collector | open-telemetry/opentelemetry-collector | monitoring |
| Alloy | grafana/alloy | monitoring |
| OpenCost | opencost/opencost | opencost |

### Namespaces

Terraform creates `mlops`, `kserve`, `monitoring`, `kyverno` and `karpenter` with Pod Security labels. The other namespaces above come from their Helm release (`create_namespace`). Workloads go in `mlops`.

## Security Architecture

### Pod Security Standards (PSA)

Namespace labels (`modules/aws-platform/namespaces.tf`, `monitoring.tf`, `kyverno.tf`):

| Namespace | Enforce | Warn | Audit | Reason |
|-----------|---------|------|-------|--------|
| `mlops` | baseline | baseline | restricted | Serving images do not set seccompProfile |
| `kserve` | restricted | restricted | restricted | KServe controller |
| `monitoring` | privileged | privileged | privileged | Node exporter needs hostPath |
| `kyverno` | privileged | - | - | Admission controller |

### Kyverno policies

| Policy | Scope | Action | Purpose |
|--------|-------|--------|---------|
| `require-resource-limits` | mlops, kserve | Enforce | CPU and memory limits on every container and init container |
| `disallow-latest-tag` | mlops, kserve | Enforce | No `:latest` and no image without a tag or digest, on containers, init containers and ephemeral containers |
| `restrict-image-registries` | mlops, kserve | Enforce | Publisher allowlist (this repository on ghcr.io, `quay.io/nginx`, `quay.io/brancz`, `kserve` and `vllm` on docker.io), on containers, init containers and ephemeral containers |
| `disallow-privileged-containers` | mlops, kserve | Enforce | No privileged container, init container or ephemeral container |
| `require-mlops-labels` | mlops | Audit | Labels on pods |
| `verify-image-signatures` | mlops | Enforce | Keyless Cosign signature on `ghcr.io/judeoyovbaire/mlops-platform/*` |
| `audit-unsigned-images` | mlops | Audit | Reports images from outside this repository |
| `require-immutable-image-tags` | mlops | Enforce | No `:main` or `:latest` |
| `disallow-loadbalancer-services` | All namespaces; in `kube-system`, `kube-public`, `kube-node-lease` and `kyverno` reported, not refused | Enforce | No Service of type LoadBalancer: nothing is exposed through a load balancer, and without a controller EKS would create an internet-facing Classic one (not yet run) |
| `add-default-networkpolicy` | New namespaces the baseline does not cover | Generate | Default-deny ingress (no effect until enforcement is on) |

The first five are applied by Terraform (`modules/aws-platform/kyverno.tf`). The rest, and the model governance set below, are synced by ArgoCD from `infrastructure/kubernetes/governance/`. Generate policies are applied from ArgoCD because Kyverno 1.19 only admits them when the submitter can create the generated kind through Kubernetes RBAC, and the CI role is an admin through an EKS access policy instead.

### Supply chain

`build-sign-publish` builds the benchmark harness image (`ghcr.io/judeoyovbaire/mlops-platform/llm-bench`), signs it by digest with keyless Cosign and attaches SLSA v1 Build L2 provenance ([ADR-008](adr/008-supply-chain-security.md)). `verify-image-signatures` admits images under that path in `mlops` only with a signature from this repository's workflow on `main`.

The policy is tested without a cluster for its pinned identity (`tests/unit/test_supply_chain_policy.py`). It has not yet verified `llm-bench` at admission, because the Jobs that run that image in the cluster (`examples/llm-inference/bench-job.yaml`) have not run yet.

Third-party images, including vLLM and the nginx sidecar, are limited to the publisher allowlist and pinned by tag or digest. They are not signature-verified.

**Model weights (prepared, not yet run).** The three benchmark services download their weights from the Hugging Face Hub at start, pinned to a commit. A fourth, `llm-qwen-1p5b-s3` (`examples/llm-inference/kserve-vllm-s3.yaml`), serves from a verified copy instead. None of this has run on a cluster:

- `scripts/weights/stage_weights.py` copies one pinned revision into the weights bucket (`models/<name>/<revision>/`) with a `manifest.json` listing the size and SHA-256 of every file. It refuses a download that differs from what the Hub publishes for that commit (SHA-256 for the large files, git object id for the small ones). The manifest has a fixed order and no timestamp, so staging the same revision again gives the same digest.
- `scripts/weights/fetch_weights.py`, the entry point of the `weights-fetch` image, is meant to run as an init container. It checks the manifest against a digest pinned in git, downloads only the files the manifest lists into a directory it empties first, and exits non-zero on any difference, emptying the directory again. `build-sign-publish` signs the image like `llm-bench`; the first one was published from commit `730ba66`. Write access to the bucket is therefore not enough to change what a GPU loads.
- The bucket and a read-only role for the ServiceAccount `mlops:vllm-weights` are in Terraform (`modules/eks/storage.tf`, `iam.tf`; `modules/aws-platform/weights.tf`).
- `kserve-vllm-s3.yaml` runs the fetcher as an init container under that ServiceAccount, mounts the result read-only into vLLM and sets the Hub client offline. Only the init container receives the role's credentials. Its manifest digest was pinned on 2026-12-07 from the hashes the Hub publishes for that commit; a manifest in the bucket that differs makes the pod fail closed.

Still to come: a first run, the first session with NetworkPolicy enforcement on (the S3 service's egress is then S3 and STS only, which keeps it from the Hub), and cold-start numbers before and after.

### Model governance

Kyverno policies on InferenceServices in `mlops` (`infrastructure/kubernetes/governance/model-registry-policies.yaml`, tested in `tests/policies/model-registry`):

| Policy | Requires |
|---|---|
| `require-model-metadata` | Labels `mlops.io/model-name`, `model-version`, `model-owner`, `model-stage` (staging, production or archived) |
| `require-model-lineage` | Annotation `mlops.io/hf-revision` set to a 40-character lowercase commit SHA |
| `enforce-semantic-versioning` | `model-version` is an integer or X.Y.Z |
| `require-production-approval` | For stage production: approver, date and ticket annotations |
| `require-model-metrics` | For stage production: an accuracy or F1 annotation |
| `protect-production-models` | A production InferenceService cannot be deleted before it is archived |
| `generate-model-audit-log` | Writes a ConfigMap per create or update |

The revision rule checks the annotation only. It does not compare it with the `--revision` argument the container runs with. The production rules have never matched a real workload: the vLLM InferenceServices are labelled `staging`.

### Pod identity

IRSA: pod-level IAM roles, no static credentials. Roles exist for the EBS CSI driver, Karpenter, Loki, Tempo and External Secrets ([matrix](irsa-access-matrix.md)).

### Network policies

**NetworkPolicies are not enforced by default.** The VPC CNI network policy agent is behind `enable_network_policy` in `modules/eks` (the deploy workflow's `network_policy` input), off until a session has run the platform with it on. The policies in `infrastructure/kubernetes/network-policies.yaml` (default deny in `mlops`, `monitoring` and `argocd`, with the allowed paths listed) are synced by ArgoCD either way. In `mlops` a pod gets DNS and nothing else unless a policy selects it: the Hub-path vLLM services get HTTPS to everywhere, and the S3-weights service gets S3 and STS only (`allow-weights-from-s3`, in Terraform because the addresses are only known there), which is how it is kept from the Hugging Face Hub. The agent runs in standard mode, so a new pod is open until its policies are attached. None of this has run on a cluster.

## Observability

### Metrics

Prometheus (kube-prometheus-stack) selects every ServiceMonitor and ScrapeConfig. Defined in `infrastructure/kubernetes/monitoring.yaml`:

```yaml
- ScrapeConfig: vllm-inference   # vLLM /metrics through the pod's sidecar on :8080
- ServiceMonitor: karpenter      # g5 spot price estimates only
```

The DCGM exporter, KEDA and Kyverno bring their own ServiceMonitors from their charts.

DCGM runs on the GPU pool and exports utilisation, memory and XID errors with dcgm-exporter 4.9 names and units. `tests/unit/test_gpu_metric_names.py` fails if an alert, dashboard or the remote-write allowlist names a series that this DCGM or vLLM version does not export.

### Alerts

The `mlops-alerts` PrometheusRule in `infrastructure/kubernetes/monitoring.yaml` defines 10 alerts: `InferenceServiceRestarts`, `InferenceServiceNotReady`, `LowGPUUtilization`, `HighGPUMemoryUsage`, `GPUXidError`, `VLLMRequestsQueued`, `VLLMKVCacheSaturated`, `KyvernoPolicyViolations` (an enforce policy refused a request, warning), `KyvernoExistingViolations` (an existing resource violates an enforce policy, info) and `KyvernoAuditFindings` (findings of audit policies on admitted resources, info). The three Kyverno expressions have `promtool` tests in `tests/alerts`. One more, `InferenceServiceDown` (the vLLM scrape target is down), is in the chart values (`infrastructure/helm/aws/prometheus-stack-values.yaml`), next to the chart's default Kubernetes rules.

Alertmanager sends critical and warning alerts to Slack only when `slack_notifications_enabled` is set; it is off by default, so alerts are visible in Alertmanager and Grafana only.

### Dashboards

Two dashboards are synced as ConfigMaps:

- **LLM serving board** (`dashboards/gpu-dashboard.yaml`): vLLM latency, queue depth and token rates, GPU utilisation and memory, spot cost per hour and per million tokens. Generated by `scripts/dashboards/llm_serving_board.py`; edit the script, not the YAML. The board in the 2026-11-29 evidence is this dashboard with that session's fixes, loaded into Grafana by hand; the generated ConfigMap has not been synced to a cluster since.
- **Cloud cost** (`dashboards/cloud-cost-dashboard.yaml`): OpenCost metrics (`opencost_pod_cost_total`, `opencost_node_cost_total`) by namespace, CPU and memory efficiency, GPU utilisation. Pricing comes from OpenCost (`modules/aws-platform/cost-observability.tf`), not constants.

### Logs and traces

Alloy ships pod logs from the `mlops`, `kserve`, `monitoring` and `argocd` namespaces to Loki. Tempo stores traces and the OpenTelemetry Collector receives OTLP. Loki and Tempo write to their S3 buckets through IRSA. Nothing on `main` emits traces today: vLLM is not configured to export them.

Loki, Tempo and the OTel Collector run with `runAsNonRoot`, `readOnlyRootFilesystem` and all capabilities dropped. Alloy runs as root to read host log files, with `privileged: false`.

### Grafana Cloud remote write (optional)

With `enable_grafana_cloud_remote_write`, Prometheus ships an allowlist of series (GPU, vLLM, KEDA, alerts, node labels and spot price) to Grafana Cloud so they outlive the cluster. Off by default.

### Network visibility

VPC Flow Logs go to CloudWatch (`modules/eks/vpc-flow-logs.tf`), 30 days retention by default.

## Resource management

```yaml
# infrastructure/kubernetes/resource-quotas.yaml (excerpt)
apiVersion: v1
kind: ResourceQuota
metadata:
  name: mlops-quota
  namespace: mlops
spec:
  hard:
    requests.nvidia.com/gpu: "4"
    limits.nvidia.com/gpu: "4"
```

The `mlops` LimitRange sets container defaults and maxima. It deliberately has no GPU entry (see the comment in the file).

Cost levers in use: spot for GPU nodes, GPU nodes removed by Karpenter when empty, one NAT gateway, and same-day teardown.

## Deployment workflow

```bash
make deploy-aws     # EKS, controllers, ArgoCD baseline (not yet timed; the previous stack took about 33 minutes)
make status-aws
make destroy-aws    # same day
```

The session procedure, with its checks, is in the [burst-session runbook](runbooks/burst-session.md); teardown is in the [teardown runbook](runbooks/teardown.md).

### CI

```
Push / pull request to main (ci-cd.yaml)
    │
    ├── pre-commit (every hook in .pre-commit-config.yaml except the Terraform validate/tflint/docs and pytest ones)
    ├── lint-python (ruff, mypy, bandit)
    ├── validate-terraform (fmt, validate, tflint)
    ├── validate-kubernetes (kubeconform, kustomize build)
    ├── test-policies (Kyverno CLI)
    ├── validate-helm
    ├── security-scan (Trivy), checkov-scan, scan-container-images
    ├── test-python
    └── terraform-plan-aws

workflow_dispatch: deploy-infra-aws (action=deploy-infra)

build-sign-publish.yaml: builds, signs and attests the llm-bench and weights-fetch images
infracost.yaml: cost estimate on pull requests that change Terraform
release.yaml: release artifacts on a tag
```

No workflow deploys a model. InferenceServices are applied by hand in a session.

## Access

No platform UI is exposed through a load balancer. The internet-facing ALBs were removed in November 2026. Access is by `kubectl port-forward` through the Makefile:

```bash
make port-forward-grafana     # localhost:3000
make port-forward-argocd      # localhost:8080
make port-forward-prometheus  # localhost:9090
```

The vLLM endpoint is reached the same way (`examples/llm-inference/README.md`).

## Component Versions

Chart versions, from `infrastructure/terraform/helm-versions.auto.tfvars` and `environments/aws/dev/variables.tf`. Renovate bumps them, so those files are the source when this table lags.

| Component | Chart version | Notes |
|-----------|---------------|-------|
| Kubernetes | 1.37 | EKS (1.36 is the documented fallback, untested) |
| KServe | v0.21.0 | `kserve-crd` and `kserve-resources`, Standard mode |
| Karpenter | 1.15.1 | Required line for EKS 1.37 |
| ArgoCD | 10.20.0 | |
| cert-manager | v1.21.3 | Required by KServe |
| kube-prometheus-stack | 92.22.0 | Prometheus, Alertmanager, Grafana |
| Loki | 6.55.0 | Last OSS chart in grafana/helm-charts; held below 7 |
| Tempo | 2.4.0 | grafana-community chart; held on 2.x |
| OpenTelemetry Collector | 0.183.2 | |
| Alloy | 1.16.0 | Log shipper |
| External Secrets | 2.15.0 | `ClusterSecretStore aws-sm` |
| Kyverno | 3.9.2 | Held below chart 3.10 (Kyverno 1.20 rejects new ClusterPolicy objects) |
| OpenCost | 2.5.34 | |
| KEDA | 2.21.1 | Not yet run on a cluster |
| DCGM exporter | 4.10.0 | Defines the GPU metric names and units. 4.10 not yet run on a cluster |
| NVIDIA device plugin | 0.20.2 | |
| vLLM | v0.32.0 | Image tag in `examples/llm-inference` |

Not every chart lists Kubernetes 1.37 as tested upstream (cert-manager 1.21 and Kyverno 1.19 did not when the cluster moved to 1.37). The sessions of 2026-11-21 and 2026-11-29 ran this stack on 1.37.

## History

Until 2026-11-29 this repository also held a classic MLOps loop: an Argo Workflows training pipeline, an MLflow registry on RDS, MLServer on KServe, a metric-gated rollback built on Argo Rollouts AnalysisRuns, Sloth SLO rules, a drift-detection library and a local Kind setup. It ran end to end on EKS in July 2026 ([retro](retros/aws-deploy-retro-2026-07.md), [evidence](evidence/)). All of it was removed from `main` ([ADR-017, addendum](adr/017-pivot-to-llm-inference-on-eks.md)) and is preserved at tag [`classic-loop-final`](https://github.com/judeoyovbaire/mlops-platform/tree/classic-loop-final). The earlier multi-cloud version is at tag [`v1-classic-mlops`](https://github.com/judeoyovbaire/mlops-platform/tree/v1-classic-mlops).

## Open design points

- **Routing.** There are no Ingress objects and no load balancer controller: the AWS Load Balancer Controller was installed and unused, and was removed in December 2026. Gateway API with the Inference Extension is the planned routing layer (roadmap).
- **Terragrunt.** Not used: [ADR-015](adr/015-shared-aws-platform-module.md) moved the platform layer into one shared module, and [ADR-017](adr/017-pivot-to-llm-inference-on-eks.md) removed the other clouds.
