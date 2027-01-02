# IRSA Access Matrix

Every workload identity on the AWS platform: which service account maps to
which IAM role, what it can touch, and where the policy lives in Terraform.

**Why this exists:** during the first live deployment (July 2026), three
identity gaps were discovered one failed deploy cycle at a time: workflow pods
with no AWS identity at all, missing KMS grants for the SSE-KMS artifact
bucket, and a serving SA that existed only on GCP. One design-review pass over
a table like this would have caught all three before any dispatch. See
[the deployment retrospective](retros/aws-deploy-retro-2026-07.md), finding
group 1. The three identities involved (Argo workflow pods, the KServe
storage-initializer SA and the MLflow server) left `main` with the classic
loop on 2026-11-29; the rules they produced still apply.

## Standing rules

1. **S3 access always means S3 grants AND KMS grants.** Every platform bucket
   defaults to SSE-KMS (`aws:kms`) with a key policy that delegates
   authorization to IAM. A caller with `s3:PutObject` but no
   `kms:GenerateDataKey` gets `AccessDenied`; reads need `kms:Decrypt`. The
   platform pattern is a statement with both actions, `Resource = "*"`,
   conditioned on `kms:ViaService = s3.<region>.amazonaws.com` so the grant is
   only usable through S3.
2. **New AWS-touching workload = new row here**, plus the design-review
   question that motivates this file: *which service account does it run as,
   and with what identity does it reach AWS?*
3. Role names follow `${cluster_name}-<component>`
   (e.g. `mlops-platform-dev-loki`).

## Workload identities (IRSA)

| Service account | Workload | AWS access | Role definition |
|---|---|---|---|
| `monitoring:loki` | Loki (log storage) | Loki logs bucket: read/write/delete + KMS data-key ops | [`modules/eks/iam.tf`](../infrastructure/terraform/modules/eks/iam.tf) (`loki_irsa`) |
| `monitoring:tempo` | Tempo (trace storage) | Tempo traces bucket: read/write/delete + KMS data-key ops | [`modules/eks/iam.tf`](../infrastructure/terraform/modules/eks/iam.tf) (`tempo_irsa`) |
| `mlops:vllm-weights` | The `weights-fetch` init container of a vLLM pod that serves staged weights (ran on 2026-12-23) | Model weights bucket: `s3:GetObject` under `models/`, `s3:ListBucket`, `kms:Decrypt` on the platform key via S3. Read-only: nothing in the cluster can write the bucket | [`modules/eks/iam.tf`](../infrastructure/terraform/modules/eks/iam.tf) (`model_weights_irsa`); ServiceAccount in [`modules/aws-platform/weights.tf`](../infrastructure/terraform/modules/aws-platform/weights.tf) |
| `external-secrets:external-secrets` | External Secrets Operator | Secrets Manager: read `${cluster_name}/*` secrets + `kms:Decrypt` via Secrets Manager | [`modules/aws-platform/external-secrets.tf`](../infrastructure/terraform/modules/aws-platform/external-secrets.tf) |
| `karpenter:karpenter` | Karpenter controller | EC2 fleet/launch-template lifecycle, spot pricing, instance-profile management, node-role `iam:PassRole`; `sqs:ReceiveMessage`/`DeleteMessage`/`GetQueueUrl` on the interruption queue (EventBridge fills it with spot interruption, rebalance, state-change and health events) | [`modules/eks/karpenter.tf`](../infrastructure/terraform/modules/eks/karpenter.tf) |
| `kube-system:ebs-csi-controller-sa` | EBS CSI driver | EBS volume lifecycle (AWS-managed CSI policy) | [`modules/eks/iam.tf`](../infrastructure/terraform/modules/eks/iam.tf) (`ebs_csi_irsa`) |

## Non-IRSA identities

| Identity | Used by | AWS access | Definition |
|---|---|---|---|
| `${cluster_name}-karpenter-node` (EC2 instance role) | Karpenter-provisioned nodes | EKS worker, CNI, ECR read-only, SSM core (AWS-managed policies) | [`modules/eks/karpenter.tf`](../infrastructure/terraform/modules/eks/karpenter.tf) |
| `mlops-platform-github-actions` (OIDC federation) | CI/CD pipeline (GitHub Actions) | Terraform provisioning: scoped to repo `main`/PR/environment subjects. Also a login token for `public.ecr.aws` (`ecr-public:GetAuthorizationToken`, `sts:GetServiceBearerToken`), which reads public images and nothing in the account. For staging weights (`stage-weights.yaml`, [ADR-022](adr/022-stage-weights-from-a-ci-runner.md)): `kms:GenerateDataKey` and `kms:Decrypt` on project-tagged keys, only through S3 and only for a `model-weights` bucket, and `s3:AbortMultipartUpload` under `models/` there. For the session copy of the vLLM image ([ADR-023](adr/023-session-ecr-copy-of-the-vllm-image.md), not run): create, delete and push to one ECR repository path per cluster, `<project>-*/vllm/vllm-openai`, and `ecr:GetAuthorizationToken` | bootstrap stack (`infrastructure/terraform/bootstrap/aws/`) |

The vLLM predictors (`examples/llm-inference`) run under the namespace's
default service account with no IAM role: they pull ungated weights from the
Hugging Face Hub and touch no AWS API. The `mlops:vllm-weights` identity above
is for the staged-weights path (JDH-401): the three services in
`kserve-vllm-s3.yaml`. `llm-qwen-1p5b-s3` ran on 2026-12-23;
`llm-qwen-bf16-s3` and `llm-qwen-awq-s3` use the same identity and have
not run.

## Gaps found while compiling this matrix (July 2026)

A record of the first pass, when the matrix had eleven identities; three of
them have since left `main` with the classic loop. The July retro fixed the
argo-workflow and kserve-inference gaps live. Writing this table surfaced
three more of the same class, fixed in the same commit that added this file:

- **Loki** and **Tempo** write to SSE-KMS buckets but had no KMS grants —
  latent, because in-cluster reads were served from ingester-local data and
  S3 flush failures were never checked.
- The **MLflow server** role had no KMS grants for its read path (UI/registry
  artifact downloads).

That was five of the eleven identities with the same missing-KMS defect,
which is the argument for standing rule 1.
