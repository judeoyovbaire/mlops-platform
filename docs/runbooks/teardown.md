# Runbook: AWS Environment Teardown

Full teardown of the AWS platform via `scripts/destroy-aws.sh`. Informed by
the July 2026 teardown, which needed four manual interventions the script
now automates — see
[the deployment retrospective](../retros/aws-deploy-retro-2026-07.md),
finding group 7.

## Before you start

1. **Cancel in-flight CI dispatches.** A deploy racing the teardown
   recreates resources mid-destroy; in July a deploy-model run recreated
   the InferenceService after the script's cleanup phase, and its orphaned
   finalizer wedged the `mlops` namespace for the entire terraform run.

   ```bash
   gh run list --workflow=ci-cd.yaml --status in_progress
   gh run cancel <run-id>
   ```

   The script also checks this (best-effort, needs `gh`) and warns.

2. **Valid AWS credentials** for the target account (`aws login` /
   `aws sso login`). Every phase needs them: kubectl cleanup, terraform,
   and the orphan sweep. Sign in again right before the teardown: an expired
   SSO token can still leave the AWS CLI working on cached role credentials
   while Terraform fails. The script's preflight checks that Terraform can
   read the state, and that the cluster API answers if the cluster exists,
   before it changes anything.

3. **Terraform backend attached.** If the environment directory was ever
   initialized with `-backend=false` (offline validation does this),
   re-initialize first or terraform destroys an empty local state:

   ```bash
   cd infrastructure/terraform/environments/aws/dev
   terraform init -reconfigure \
     -backend-config="bucket=mlops-platform-tfstate-<ACCOUNT_ID>" \
     -backend-config="key=mlops-platform/dev/terraform.tfstate" \
     -backend-config="region=eu-west-1" \
     -backend-config="use_lockfile=true" \
     -backend-config="encrypt=true"
   terraform state list | wc -l   # must NOT be 0 for a live environment
   ```

## Run

```bash
./scripts/destroy-aws.sh          # interactive confirmation
./scripts/destroy-aws.sh --force  # skip prompts
```

A preflight runs first and stops before anything changes if Terraform
cannot read the state (expired credentials), if the cluster exists but the
state is empty (backend not attached), or if the cluster exists and its API
does not answer an authenticated request (a proxy client on the laptop, or no access entry). Set
`SKIP_API_PREFLIGHT=1` to skip only the API check, for example when the
cluster is already deleting and no Kubernetes resources remain in state.

Phases:
1. **Kubernetes cleanup** — detach the ArgoCD `platform-baseline` Application
   (orphan, no cascade, so self-heal cannot recreate what follows), Kyverno
   webhooks/policies, KEDA ScaledObjects, InferenceService
   deletion (finalizers cleared while the controller still exists),
   Karpenter nodeclaims/pools.
2. **Terraform destroy** — with one retry; before the retry the script
   clears finalizers on namespaces stuck `Terminating` and runs the orphan
   sweep once. If the retry also fails, the script exits nonzero without the
   final sweep and verification; fix the error and run it again.
3. **Orphan sweep** — Karpenter instance profiles, CloudWatch log groups,
   stray EC2 instances/ENIs, PVC-created EBS volumes, soft-deleted
   Secrets Manager entries.
4. **Verification** — checks all of the above plus cluster S3 buckets,
   the Karpenter interruption queue and rules, and the session ECR
   repository (`<cluster name>/vllm/vllm-openai`, which exists only after a
   deploy with `session_image=true`; that check is written and has not run
   on an account); exits nonzero listing anything that survived. The
   script deletes no repository itself: Terraform does, with the cluster.

Expect 30–45 minutes; the EKS node groups and the control plane are the slow
resources. (That figure dates from when the stack included RDS; the
2026-11-01 teardowns took 12.5 to 15 minutes.)

## Terraform-side guarantees

- Dev S3 buckets set `force_destroy = true` (versioned buckets otherwise
  refuse deletion while any object versions exist).
- The session ECR repository sets `force_delete` outside prod (a
  repository that holds an image otherwise refuses deletion). Not yet run.
- Dev secrets set `recovery_window_in_days = 0` (otherwise soft-deleted
  entries linger for 30 days and collide with recreated stacks).

## What intentionally survives

Bootstrap resources: the tfstate bucket, its KMS key (~$1/month), and the
`mlops-platform-github-actions` OIDC role. They are the redeploy capability:
one `deploy-infra` dispatch rebuilds the platform. KMS keys created by the
environment enter `PendingDeletion` (30-day window, no billing).

## After

```bash
kubectl config delete-context <cluster-context>
```

If verification reported issues, each check names the resource type —
delete manually and re-run the script's verification by re-invoking it
(all phases are idempotent).
