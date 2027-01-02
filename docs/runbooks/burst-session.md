# Runbook: AWS Burst Session

Every GPU phase is a burst session: build the platform, measure, commit the
evidence, and tear it down the same day. This runbook is the repeatable
procedure on the project's own account (183590992229, eu-west-1). It was
written from the first dry run on 2026-11-01 and confirmed by a clean cycle the
same evening; both are recorded at the end.

The dry-run fixes (PRs #121, #122 and #123) are on `main`. The dry run and
the sessions up to 2026-11-29 also deployed RDS, MLflow and the Argo
controllers, which have since left `main`; the dated records below mention
them as they were.

## Guardrails that are always on

| Guardrail | Setting |
|---|---|
| Monthly budget | `mlops-platform-gpu-monthly`, 110 USD, email at 50% and 100% of actual spend |
| Idle guard | `mlops-platform-idle-guard-daily`, 3 USD per day, email at 100% of actual spend. Idle days cost cents (S3 state, KMS), so it only fires when something was left running. |
| Cost Anomaly Detection | Default services monitor, daily subscription |
| Karpenter GPU pool | g5.xlarge, g5.2xlarge and g5.4xlarge (one A10G each); `limits`: 2 GPUs, 32 vCPU, 128Gi; spot only; `consolidationPolicy: WhenEmptyOrUnderutilized` after 1 minute; `expireAfter: 4h` |
| Spot quota | All G and VT Spot Instance Requests: 32 vCPU since 2026-12-23, which is two g5.4xlarge. It was 8 vCPU before, and the pool was g5.xlarge only from 2026-11-29, after EC2 picked a g5.2xlarge that used the whole quota and left the second GPU pod without a node. With one type the pool got no node at all on 2026-12-08 and 2026-12-22; on 12-08 the larger sizes scored 1 as well, on 12-22 a request that accepted them scored 9. |
| GPU node price | Spot, eu-west-1, 2026-12-23: g5.xlarge 0.66 to 0.75 USD per hour, g5.2xlarge 0.74 to 1.01, g5.4xlarge 1.10 to 1.13. EC2 picks the size, so two GPU nodes can cost about 2.27 USD per hour, against 1.50 for two g5.xlarge. |

The budgets and the anomaly monitor were created by hand, outside Terraform,
and survive teardown. They run on billing data that lags by hours, so they are
next-day backstops, not in-session alarms. `expireAfter: 4h` replaces a node
while pods still need it; it does not stop spend. Keep any single benchmark
under 4 hours, and treat the teardown as the real stop.

## Before the session

1. **Sign in.** `aws sso login --profile mlops`. Use only the `mlops` profile.
   The session lasts about an hour, so sign in again before the teardown
   (see [Teardown](#teardown)).
2. **Network.** The EKS API endpoint is not reachable through a
   traffic-inspecting proxy client on the laptop (every request is reset).
   Turn the proxy client off for the session. Without cluster API
   access, the teardown cannot remove the Helm and Kubernetes resources.
   AWS CloudShell is the alternative, with two caveats: install the CI
   Terraform release there (see step 3), and put the provider cache under `/tmp`
   (`export TF_DATA_DIR=/tmp/tf-dev TF_PLUGIN_CACHE_DIR=/tmp/tf-plugins`),
   because the 1 GB home directory cannot hold the providers.
3. **Local tools.** Terraform must read state written by CI, so use the
   release pinned in `TERRAFORM_VERSION` (`.github/workflows/ci-cd.yaml`;
   Renovate bumps it), both for the teardown and for the sweep's
   `terraform state list`. With tfenv: `tfenv install <that version>`, then
   use it for the session.
4. **CA bundle (proxy client on only).** The `mlops` profile has no `ca_bundle`;
   while the proxy client is on, prefix AWS commands with
   `AWS_CA_BUNDLE=$HOME/.aws/system-ca-bundle.pem`.
5. **Nothing running.** Both lists are empty, and so is the cluster list:
   ```bash
   gh run list --workflow=ci-cd.yaml --status in_progress
   gh run list --workflow=ci-cd.yaml --status queued
   aws eks list-clusters --profile mlops
   ```
6. **GPU capacity (GPU sessions only).** Read the spot placement score for
   what the pool can launch before dispatching:
   ```bash
   AWS_PROFILE=mlops ./scripts/check-gpu-capacity.sh
   ```
   It exits non-zero under a score of 5 for two nodes of the pool's three
   types (g5.xlarge, g5.2xlarge, g5.4xlarge) in eu-west-1. A score of 1 or 2
   is a clear no: on 2026-12-08 and 2026-12-22 it was 1 in all three zones
   for g5.xlarge, then the pool's only type, the cluster ran for well over
   an hour each time and no GPU node came. From 3 up to the threshold is a
   judgement: the threshold is a first guess, and no session that got nodes
   has recorded its score. The score is for the set, not for a size: on
   2026-12-23 the set scored 9 because g5.4xlarge did, while g5.xlarge alone
   still scored 1, so expect the larger, dearer nodes when the smaller ones
   are short (`--instance-types g5.xlarge` scores one size). Note which
   instance type each GPU node is and its spot price, and use that price for
   the benchmark's cost per token. Keep the output with the session's
   evidence either way. Both failed sessions were in the
   afternoon; the one session with g5 nodes, 2026-11-29, got them at 05:03
   UTC. The deploy can also run the check itself and stop before
   Terraform (`-f gpu_capacity_check=true`), once the deploy role has
   `ec2:GetSpotPlacementScores` (bootstrap stack, applied by hand).
7. **Bootstrap stack applied (every session).** The deploy job logs in to
   `public.ecr.aws` before Terraform and stops there, before anything is
   created, if the deploy role lacks `ecr-public:GetAuthorizationToken` and
   `sts:GetServiceBearerToken`. Apply
   `infrastructure/terraform/bootstrap/aws` by hand after any change to it.
   Staging weights from a runner (`stage-weights.yaml`) needs the same
   stack for its key and upload statements. So does a deploy with
   `-f session_image=true`, for the `ecr:` actions on the session
   repository. Its preflight, before Terraform, tries two of them: the
   login token, and a describe of the repository by name. A role without
   either is expected to stop there (not tried against an account). It cannot try the rest: creating the repository
   first runs in Stage 1 and the push in the copy step, when the cluster
   is already billing, so a role that has only part of the statement
   fails there and not before.
8. **No merges during the session.** The dispatch shares the `main`
   concurrency group with push runs. It waits behind an in-progress push run
   (about 10 minutes after a merge), and a further merge while it waits
   cancels it.

## Deploy

Deploys run in GitHub Actions with the OIDC deploy role, which is the IAM that
the session tests. (`make deploy-aws` in the README runs the same Terraform
locally with your SSO credentials, so it skips testing that role. It does so
in one plan and apply, not in the two stages below, and also enforces
NetworkPolicy by default; that path has not been run with enforcement on.)

```bash
gh workflow run ci-cd.yaml --ref main \
  -f cloud=aws -f environment=dev -f action=deploy-infra
# GPU session: add -f gpu_capacity_check=true to stop before Terraform on a
# low spot placement score (needs the bootstrap stack applied, step 6 above).
# NetworkPolicy is enforced unless the dispatch says -f network_policy=false.
# Written, not yet run: add -f session_image=true to create the session ECR
# repository and copy the vLLM image into it by digest between the two
# stages (needs the bootstrap stack applied, step 7 above).
gh run list --workflow=ci-cd.yaml --event workflow_dispatch -L1   # note the run id
gh run watch <run-id>
```

What the run does, after the validation jobs it waits on:

| Step | What happens | First dry run |
|---|---|---|
| Terraform Plan (AWS) | Plans only `module.eks` while no cluster exists | about 1 min |
| Stage 1 (EKS) | VPC, NAT, EKS 1.37, the managed node group, S3, KMS, IRSA, access entries, and with NetworkPolicy enforcement (the default) the STS interface endpoint: three interfaces, about 0.033 USD per hour together | VPC and EKS 12 min; RDS, since removed, 8 min more (the first attempt stopped at RDS) |
| Stage 2 (Kubernetes) | Controllers via Helm, then the ArgoCD `platform-baseline` Application and its gate (Synced and Healthy, capped at about 21 minutes) | 17 min, about 11 of them the gate waiting on an OOMKilled ArgoCD controller; expect 6 to 8 min with #122 |

The clean cycle took 33 minutes from dispatch: about 13 for queueing and the
validation jobs, 11 for Stage 1 and 7.5 for Stage 2. Those timings include
RDS, MLflow and the Argo controllers; without them a deploy took 23 minutes
from dispatch on 2026-12-08 and 22 min 34 s on 2026-12-23. Allow 45 minutes; a wait behind a push run comes on top.

With `-f session_image=true` (written on 2027-01-02, not yet run; see
[ADR-023](../adr/023-session-ecr-copy-of-the-vllm-image.md)) two steps are
added. A preflight before Terraform stops the deploy if the role cannot get
an ECR token or may not describe the repository by its name (step 7 above
says what that does not show). After Stage 1, "Copy the vLLM image to the session repository"
runs `scripts/copy-session-image.sh` on the runner, for up to 15 minutes; how
long the copy takes has not been measured. That step may fail without
failing the deploy: Docker Hub is read anonymously and limits pulls by
source address. Read it before applying anything. Its summary shows the
digest on Docker Hub and the digest in ECR, and only when it says the two
are equal (copied, or already there) may the image reference be rewritten
as described under "JDH-376, benchmark version 2", step 1. If the step
failed, or the run carries its warning, apply the manifests unmodified: the
session then runs from Docker Hub, as every session so far has. Use the
same value on every dispatch of a session: a dispatch without the input on
a cluster that had it deletes the repository and its images and removes
its entry from the registry allow-list.

The account id in that run's log and summary: the copy step masks it and
the script takes it out of what skopeo and aws write to stderr, but the
steps before it do not, and whether the mask holds for later steps and the
summary has not been checked. Terraform prints it in backend arguments and ARNs, as in
every deploy, and "Get Outputs" writes every Terraform output to the run
summary: with the input on that includes `vllm_image_repository`, the
repository URL, beside the ARN outputs already there.

### Cancel or recover

- Cancel a run with `gh run cancel <run-id>`.
- A cancelled `terraform apply` can leave the state lock held; the next init
  or the teardown then fails on the lock. Clear it with
  `terraform force-unlock <lock-id>` (the id is in the error).
- After a failed deploy, either fix and dispatch again (the run resumes from
  state, as it did on 2026-11-01), or tear down as is.
- Before any teardown, make sure no deploy is running (see
  [teardown.md](teardown.md), "Before you start").

## Checks on the live cluster

```bash
export AWS_PROFILE=mlops AWS_REGION=eu-west-1
export KUBECONFIG=$(mktemp)
aws eks update-kubeconfig --name mlops-platform-dev --kubeconfig "$KUBECONFIG"
```

Your IAM Identity Center admin role has a cluster-admin access entry
(`human_admin_role_arns`), so the EKS console also shows workloads.

1. **Baseline.** `kubectl -n argocd get application platform-baseline` shows
   `Synced` and `Healthy`. If it stays `OutOfSync`, list the drifting
   resources and compare live against Git; server-side defaults belong in
   `ignoreDifferences` or written out in Git.
   ```bash
   kubectl -n argocd get application platform-baseline \
     -o jsonpath='{range .status.resources[?(@.status=="OutOfSync")]}{.kind}/{.namespace}/{.name}{"\n"}{end}'
   ```
2. **Pods.** This prints "No resources found" when every pod is running or
   finished; also scan the READY column of `kubectl get pods -A` for `0/1`.
   ```bash
   kubectl get pods -A --field-selector=status.phase!=Running,status.phase!=Succeeded
   ```
   For any crash loop, check `lastState.terminated.reason` first; two of the
   first session's failures were `OOMKilled`.
3. **Nodes.** `kubectl get nodeclaims`. A Karpenter node that nobody asked for
   is a sizing problem; on 2026-11-01 the Loki chunks cache (9830Mi request)
   pulled in an on-demand r6a.large (JDH-418).
4. **Kyverno failures.** Three alerts (JDH-434).
   `KyvernoPolicyViolations` (warning) is a request an enforce policy
   refused: find out what. It should be silent on a platform nobody is
   probing; a session's own denied test pods raise it, dry runs included.
   `KyvernoExistingViolations` (info) is a resource that already exists and
   violates an enforce policy; none was seen on 2026-12-08.
   `KyvernoAuditFindings` (info) is expected as soon as a vLLM example runs:
   `audit-unsigned-images` reports the vLLM and nginx images, which are
   third-party and unsigned, and `require-mlops-labels` reports the
   Deployment KServe creates without an `app.kubernetes.io/name` label. At
   13:30 UTC on 2026-12-08, before the session's probes, those two were all
   18 failures. If any of the three fires for another reason, save the
   breakdown before teardown. In Prometheus:
   `sum by (policy_name, rule_name, policy_validation_mode, rule_execution_cause, resource_kind, resource_namespace) (kyverno_policy_results_total{rule_result="fail"})`.
   Only `enforce` with cause `admission_request` is a request Kyverno
   blocked. `background_scan` rows are existing resources that violate, and
   `audit` rows are findings on resources that were admitted.

### GPU session checks

The CPU-only session of 2026-11-21 ran the live checks that twelve tickets
had left behind; its record says which were completed. Its plan is kept with
that record:
[`docs/evidence/session-2026-11-21/plan.md`](../evidence/session-2026-11-21/plan.md).

A Renovate AMI pull request (label `gpu-session-required`) is merged only
after the NVIDIA driver on that release has run the vLLM smoke on a GPU
session.

The first GPU session covered JDH-376 (vLLM on g5, the benchmark), JDH-399
(DCGM on the Karpenter pool, vLLM `/metrics`, GPU alerts on real series) and
JDH-421 (vLLM v0.32 starts on g5, auth on every route).

**Done on 2026-11-29**: results and findings in
`docs/evidence/session-2026-11-29/README.md` and
`examples/llm-inference/results/README.md`. **Run again on 2026-12-23**
with dcgm-exporter 4.10, autoscaling, staged weights and NetworkPolicy
enforcement: `docs/evidence/session-2026-12-23/README.md`, which also lists
the checks below that were skipped. **And on 2026-12-31**, with the two 7B
models, the open loop and the drain:
`docs/evidence/session-2026-12-31/README.md`. The checklists below stay as
the procedure for the next GPU session.

**JDH-399 checks on that session.** With `examples/llm-inference/kserve-vllm.yaml`
applied and `llm_bench.py` running:

1. `kubectl -n monitoring get ds dcgm-exporter`: DESIRED equals the number of
   GPU nodes (it was 0 with the old nodeAffinity) and the pod is Ready (its
   log shows the GPU; the pod has no GPU request and relies on the AMI's
   NVIDIA runtime). The pods still fit the smallest pool size (g5.xlarge, 4 vCPU):
   the exporter adds 100m of CPU requests next to the vLLM pod's 3.05.
2. Prometheus targets: `serviceMonitor/monitoring/dcgm-exporter`,
   `scrapeConfig/monitoring/vllm-inference` and
   `serviceMonitor/monitoring/karpenter` are UP (the vLLM target exists
   only if the `mlops.io/serving-runtime` label reached the pod).
3. Series exist, with the labels the rules use:
   `DCGM_FI_DEV_GPU_UTIL_RATIO` (`hostname`, `gpu`, and `pod`/`namespace` of
   the vLLM pod, not of the exporter), `DCGM_FI_DEV_FB_CAPACITY_BYTES`,
   `vllm:num_requests_waiting`, `vllm:kv_cache_usage_perc`,
   `vllm:time_to_first_token_seconds_bucket`,
   `kube_node_labels{label_node_type="gpu"}` and
   `karpenter_cloudprovider_instance_type_offering_price_estimate` (g5 only).
4. Alerts `LowGPUUtilization`, `HighGPUMemoryUsage`, `GPUXidError`,
   `VLLMRequestsQueued` and `VLLMKVCacheSaturated` evaluate on series
   (`health=ok`, not "no data"). Note the idle framebuffer ratio under vLLM's
   0.90 preallocation and adjust the 0.97 threshold if it sits above it.
5. Grafana, MLOps folder, "LLM Serving on GPU": every panel has data during
   the run; the cost-per-hour panel matches the spot price of the node within
   a few cents. Screenshot to `docs/evidence/` (the JDH-399 exit criterion).

**dcgm-exporter 4.10 checks.** 4.10 serves the probes from
a separate listener (port 9401, `/healthz` and `/readyz`; `/health` on the
metrics port is gone). With this repo's values, the chart-managed config gains
three keys: `server.listen_health: :9401`, `sources.dcgm.detect_mig_changes`
(on, every 10s) and `sources.dcgm.hostengine_unreachable_timeout: 5m`. The
values file overrides none of them. 4.10 ran on GPU nodes on 2026-12-23. The
checks below were read on the two g5.xlarge nodes, the first at 9 minutes
and not ten; on the g5.2xlarge nodes only the series were read, and the pod
status on one of them. The MIG watch and the host-engine timeout were not exercised. `/readyz` also means
more than `/health` did: it answers 503 during metric warm-up and again
when the DCGM connection is lost. On top of the JDH-399 checks:

1. The pod becomes Ready and stays up:
   `kubectl -n monitoring get pods -l app.kubernetes.io/name=dcgm-exporter`
   shows `1/1`. A pod that cannot answer on 9401 stays `0/1` for five
   minutes (the startup probe allows 60 tries, 5 seconds apart) and then
   restarts about every five minutes; `0/1` without restarts after that means `/readyz`
   is returning 503. Look again at ten minutes for `RESTARTS 0`.
2. `kubectl -n monitoring describe ds dcgm-exporter` lists the liveness
   probe on `/healthz` and the readiness probe on `/readyz`, and the image
   tag is `4.10.0` (chart and image move together).
3. The log reports the version and the health listener; save the output with
   the DaemonSet listing under `docs/evidence/`:
   ```bash
   kubectl -n monitoring logs ds/dcgm-exporter | grep -E 'Starting dcgm-exporter|HTTP health listener bound'
   ```
   Expect `Version=4.10.0` on the first line and a bound address on the second.
4. JDH-399 check 3 still returns `DCGM_FI_DEV_GPU_UTIL_RATIO` and
   `DCGM_FI_DEV_FB_CAPACITY_BYTES` with the same labels and units (a ratio
   between 0 and 1, bytes), and the dcgm-exporter target stays UP in Prometheus.

**JDH-400 checks on a GPU session** (autoscaling; first run on 2026-12-23,
where steps 4, 7 and 8 were left incomplete: no board readings or screenshot,
no `kubectl describe hpa`, no check for leftovers after the teardown. Run
again on 2026-12-31 without step 6, with the screenshots and the
`describe`. KEDA 2.21 lists Kubernetes 1.34 to 1.36 as tested
and the cluster runs 1.37). Deploy only the 1.5B model, then
`examples/llm-inference/autoscaling.yaml`. Record each result in
`examples/llm-inference/results/`:

1. KEDA is healthy: three pods Ready in `keda`,
   `kubectl get apiservice v1beta1.external.metrics.k8s.io` is Available, and
   `serviceMonitor/keda/keda-operator` is UP in Prometheus.
2. Before applying the ScaledObject, `kubectl get hpa -n mlops` shows none for
   `llm-qwen-1p5b` (the `external` class) and one each for any other model.
   After applying it: `kubectl get scaledobject -n mlops` is READY True with
   no FALLBACK, and `keda-hpa-llm-qwen-1p5b` reports a number, not
   `<unknown>`, against a target of 24 (avg).
3. Run the load from inside the cluster with the Jobs in
   `examples/llm-inference/bench-job.yaml` (README there, "Autoscaling"),
   never through `kubectl port-forward` (to a pod or to the Service it pins
   to one pod). The Jobs run the signed
   `llm-bench` image. Kyverno verifies it when the Job is created, so a
   failure is an error from `kubectl apply`. Record, as the evidence:
   `kubectl get clusterpolicy verify-image-signatures` is Ready, and
   `kubectl get job -n mlops llm-bench-below-target -o
   jsonpath='{.spec.template.spec.containers[0].image}'` shows the tag
   rewritten to a digest. Run 1, 16 clients for about five minutes: stays at
   one replica. Run 2, 48 clients across the scale-out: note the times of
   (a) load start (`kubectl logs --timestamps`), (b) the HPA
   event `New size: 2`, (c) the second NodeClaim, (d) the second pod Ready.
   (b) minus (a) is the decision time, (d) minus (b) the time to capacity.
   The ScaledObject may show FALLBACK True while no pod is Ready; that is the
   empty-result setting, not a fault.
4. TTFT p50 and p95, one harness run each: one replica at 16 clients (run 1),
   48 clients across the scale-out (run 2: one figure for both phases, so
   read the queueing phase off the board's TTFT panel), two replicas at 48
   (run 3, started once both are Ready). "Requests waiting" on the board
   returns to 0 and both pods show requests running.
5. Scale-in: start run 4 (16 clients) right after run 3. The HPA goes back
   to 1 about five minutes later while run 4 is still sending, the second
   node's instance is terminated about two minutes after that (measured
   before the 45 s wait; expect about 45 s more; its NodeClaim
   stays listed for about five more), and run 4's failure count shows what
   was cut off on the removed pod: 7 of 4,000 on 2026-12-23, before the
   predictors had a wait before stopping. With the 45 s `preStop` wait the
   expected count is 0 (it was 0 of 4,000 on 2026-12-31, and the pod was
   Terminating for 46 s), and the removed pod should show Terminating for
   about 45 s with both containers still running
   (`kubectl get pod -n mlops -w`, saved with timestamps). A count above 0
   is a finding: save the harness's `first_error` and the removed pod's
   sidecar log. Cost: one more GPU node at its spot price
   for the minutes the second replica existed.
6. Failure path, under load at two replicas: point the trigger at a dead
   port for about two minutes, which leaves Prometheus and the board up
   (`kubectl -n mlops patch scaledobject llm-qwen-1p5b --type=json -p '[{"op":"replace","path":"/spec/triggers/0/metadata/serverAddress","value":"http://prometheus-kube-prometheus-prometheus.monitoring.svc:9099"}]'`,
   then `kubectl apply -f autoscaling.yaml` to put it back). The ScaledObject
   shows FALLBACK True, `keda_scaler_detail_errors_total` rises and the
   replica count does not change.
7. Screenshot of the board's "Autoscaling" row over the whole run to
   `docs/evidence/`, and `kubectl describe hpa keda-hpa-llm-qwen-1p5b`.
8. Teardown deletes the ScaledObject and the external-metrics APIService
   before the KEDA release (`scripts/destroy-aws.sh`, step 3b); check no
   `scaledobjects.keda.sh` CRD
   or `external.metrics.k8s.io` APIService is left and the `mlops` and `keda`
   namespaces are gone.

**JDH-401 checks on a GPU session** (weights from S3, verified before
vLLM starts). Admission, IRSA, fetch and verify, and the wrong-digest case ran
on 2026-12-08 on a CPU pod against a test manifest of the model's eight
small files, and on 2026-12-23 with the real model served by vLLM on a GPU. Commands are in
`examples/llm-inference/README.md`, "Serving from staged weights". The proxy
client must be off for the staging step (the Hub). Record each result in
`examples/llm-inference/results/`:

1. Terraform created the `model-weights` bucket and the ServiceAccount
   `mlops:vllm-weights` with its role annotation
   (`kubectl get sa vllm-weights -n mlops -o yaml`).
2. Staging: `stage_weights.py` finishes and prints the manifest digest. The
   bucket is created by the deploy and destroyed by the teardown, so staging
   cannot be done ahead of the session: start it as soon as Stage 1 (EKS) of the
   deploy has finished. From a runner (not yet run in a session; keep its
   run summary and the two disk readings with the evidence):

   ```bash
   gh workflow run stage-weights.yaml --ref main -f environment=dev -f action=stage
   ```

   Wait for its stage jobs to be green before applying a service that reads
   what they stage: the manifest is uploaded last, and a pod that starts
   before it fails in its init container and backs off.

   It has its own concurrency group, so it does not wait behind the deploy.
   The fallback is the laptop, from a fast link or CloudShell. On 2026-12-08
   the 3 GB upload timed out at about 0.2 MB/s. A run that stopped is
   continued with the same `--workdir` and `--resume`, which saves the
   download and the files already in the bucket; the file that was being
   uploaded starts again from its first byte, so on a slow link only
   `--upload-concurrency 1` or a better link helps.
   Running it with `--manifest-only` prints the same digest, and both equal
   the one pinned in `kserve-vllm-s3.yaml` (the 1.5B model's pinned on
   2026-12-07; the two 7B models' on 2027-01-02, never staged). A
   difference means the Hub revision or the manifest format changed: stop and
   find out which before applying. That file holds three services: apply it
   with `-l`, as the README does, never whole.
3. Admission: a pod appears, so Kyverno accepted the `weights-fetch`
   signature on the Deployment KServe made (a refusal shows in the
   InferenceService's events, not at `kubectl apply`). The Deployment's
   generation stays put (`kubectl get deploy -n mlops -w`): the image is
   already pinned by digest, so the policy's rewrite must not make KServe
   and Kyverno patch it in turns.
4. The init container log lists every file as verified and the pod becomes
   Ready with `HF_HUB_OFFLINE=1`: vLLM v0.32 starts from a local directory.
   The pod gets AWS credentials with `automountServiceAccountToken: false`;
   if the init container reports `NoCredentialsError`, that setting is the
   first suspect. `kubectl exec` into `kserve-container` and check that
   `AWS_ROLE_ARN` is not set there (the `skip-containers` annotation).
5. Negative case: with a wrong digest the pod stays in `Init:Error` and the
   `kserve-container` never starts. Keep the init container's log line.
6. Cold start, from the container timestamps, not the pod conditions (on a
   cold node those include both image pulls): the init container's
   startedAt to finishedAt is fetch and verify, `kserve-container`'s
   startedAt to Ready is the load. Compare on a warm node with the Hub-path
   figure for the same model (1 min 33 s from apply to Ready on 2026-11-29).
7. One request through the sidecar returns a completion from `qwen25-1.5b`.
8. The pod rules now read init containers (limits, `:latest`, registries,
   privileged) and ephemeral containers (all but limits). They are CLI-tested
   in `tests/policies/pod-rules`. Shown live on 2026-12-08, on CPU pods
   (`docs/evidence/session-2026-12-08/kyverno-pod-rules-live.txt`): for init
   containers the registry, `:latest` and no-tag cases, and limits through a
   Deployment only; for ephemeral containers the registry and no-tag cases.
   Not shown: a bare Pod whose init container has no limits was admitted
   (most likely the LimitRange fills them in first), and a privileged init
   container was refused by Pod Security before Kyverno's rule was reached.
   The S3 pod starting is the positive case. For the negative case, with `POD` the
   service's pod (`kubectl get pod -n mlops -l
   serving.kserve.io/inferenceservice=llm-qwen-1p5b-s3 -o name`):

   ```bash
   kubectl debug -n mlops "$POD" --profile=restricted --image=busybox:1.37 -- sleep 300
   ```

   should be denied by `restrict-image-registries`, and the
   same with `--image=quay.io/nginx/nginx-unprivileged:1.31.7-alpine` should
   be admitted. Use `--profile=restricted` and no `--target`: with `--target`
   the default profile adds `SYS_PTRACE`, and Pod Security in `mlops` refuses
   that before Kyverno sees the request. Both cases behaved this way on a
   probe pod on 2026-12-08 (and an untagged image was denied by
   `require-image-tag`); on 2026-12-23 the busybox case was denied on the vLLM
   pod, and the admitted-image case was not run there. Keep the
   message either way. A debug container in `mlops` or `kserve` then needs an
   image from an admitted publisher. The list no longer admits
   `*.amazonaws.com`. A denied pod is never created, so look for the denial,
   not the pod: `kubectl get deploy,pod -n kserve` is Ready, and
   `kubectl get events -n mlops` and `-n kserve` show no
   `restrict-image-registries` denial (on 2026-11-29 it surfaced as an event
   on the InferenceService). No image listing for `kserve` was ever recorded:
   keep `kubectl get pods -n kserve -o jsonpath='{..image}'` with the evidence.

Not covered by this: a node-local cache. Blocking Hub egress at the network
is the next list.

**NetworkPolicy checks (JDH-401 part 2), after everything above has passed.**
Enforcement is on by default since January 2027; no deploy has run since then,
and in the three sessions below the dispatch asked for it. On 2026-12-31 it
was on from the first deploy of the session, which is what the default now
does (the input was read from the dispatch command and is not in a capture;
the first attempt failed in stage 2 on a chart pull and the job was rerun,
so a deploy from empty state that goes through in one pass with it on has
not been shown). It ran on 2026-12-08 for 38 minutes
with no GPU pod (`docs/evidence/session-2026-12-08/README.md`): steps 1 to 5
and 7 to 9 were run, without step 1's request through the S3 service (no
predictor ran), and with 4 and 5 on CPU probe pods in place of the vLLM
services; the step 4 pod waited 30 s in an init container so that its policy
was attached. It ran again on 2026-12-23 with both vLLM services on GPU
nodes, step 6 included
(`docs/evidence/session-2026-12-23/README.md`). It enforces every
policy in `infrastructure/kubernetes/network-policies.yaml`, the KEDA chart's
own, and `allow-weights-from-s3` at once. To tell what the policies break
from what was broken already, deploy once with `-f network_policy=false`,
check that the platform is healthy, and dispatch again without it; the steps
below are written for that order. With enforcement on from the first deploy,
steps 1 and 2 fall away:

1. Before: note `kubectl get pods -A | grep -v Running` (should be empty apart
   from completed Jobs), Prometheus targets up
   (`count by (job) (up == 0)` returns nothing), and one request through the
   S3 service.
2. Turn it on: dispatch the deploy again without `network_policy=false` (the
   input sets `enable_network_policy`). Terraform updates the VPC CNI add-on,
   creates the STS interface endpoint and adds the STS rule to
   `allow-weights-from-s3`. A later dispatch with `network_policy=false`
   is meant to turn enforcement off and remove the endpoint; that has not
   been run on a cluster.
   The deploy role created the endpoint with private DNS on 2026-12-08
   without any Route 53 permission. That first deploy with it on failed all the
   same, on `eks:DescribeUpdate` while waiting for the add-on update; the
   action is now in the bootstrap stack's policy, which is applied by hand.
   If it fails there again, the role was not updated: dispatch again (the
   update itself goes through) and apply the bootstrap stack afterwards.
3. The agent is on: `kubectl get ds aws-node -n kube-system -o
   jsonpath='{.spec.template.spec.containers[*].args}'` shows
   `--enable-network-policy=true`, and `kubectl get policyendpoints -A` lists
   an object per policy.
4. The proof (the ticket's exit criterion). Restart the S3 service's pod so it
   starts under enforcement, and wait for Ready. That alone proves little: the
   init container calls STS and S3 in the pod's first seconds, possibly before
   the policy is attached. So test from the running pod, with `POD` as in
   check 8:

   ```bash
   PROBE="import socket,ssl,sys; h=sys.argv[1]; s=ssl.create_default_context().wrap_socket(socket.create_connection((h,443),timeout=10),server_hostname=h); print(h,'reached',s.version())"
   probe() { kubectl exec -n mlops "$POD" -c kserve-container -- python3 -c "$PROBE" "$1"; }
   ```

   `probe huggingface.co` times out; `probe sts.eu-west-1.amazonaws.com` and
   `probe s3.eu-west-1.amazonaws.com` print `reached`. The probe stops at the
   TLS handshake on purpose: STS and S3 answer `GET /` with a redirect to
   `aws.amazon.com`, which the policy blocks, so a client that follows
   redirects reports both as unreachable (it did on 2026-12-08). From a
   Hub-path pod, the Hub answers.
   `kubectl get policyendpoints -n mlops -o yaml` shows the S3 ranges and
   three /32 addresses for STS. Keep all of it.
5. The Hub-path services still start (restart one): `allow-weights-from-hub`.
6. A bench Job still reaches its predictor through the Service
   (`allow-bench-egress`; the VPC CNI allows a ClusterIP only when the rule's
   selector matches the Service's selector, so the rule names each predictor
   Service). `kubectl get policyendpoints -n mlops -o yaml` should list the
   predictor's ClusterIP.
7. Control-plane calls into pods, which AWS does not document as exempt:
   apply and delete a trivial `PrometheusRule` (Prometheus operator webhook,
   `monitoring`), an `InferenceService` with `--dry-run=server` (KServe
   webhook, `kserve`), and `kubectl get --raw
   /apis/external.metrics.k8s.io/v1beta1` (KEDA, aggregated API). Time each
   one. The Prometheus operator's webhook ignores failures, so a blocked call
   shows as a delay of about ten seconds and then success, not as an error;
   the KServe one fails. A delay means the VPC range rule did not match. For
   KEDA, `kubectl get policyendpoints -n keda -o yaml` and the operator's log
   show whether it reaches the API server.
8. Prometheus targets again: the same query returns nothing. Expect kubelet,
   node-exporter, CoreDNS and OpenCost to be the ones at risk; they were added
   to `allow-monitoring-egress` unverified.
9. Step 1's pod listing again, and `kubectl get applications -n argocd`:
   Synced and Healthy.
10. If something is broken and not quickly explained, turn it off (dispatch
    with `-f network_policy=false`; not yet run on a cluster, and the
    NetworkPolicy objects stay, since ArgoCD syncs them), record what failed,
    and fix it in a PR. Denied flows:
    add `nodeAgent.enablePolicyEventLogs` to the add-on configuration for a
    run (it takes about one vCPU per node, so not by default) and read
    `/var/log/aws-routed-eni/network-policy-agent.log` on the node.

Standard mode leaves a new pod open until its policies are attached; how long
that takes has not been measured. The probe in step 4 proves the steady state,
not the first moments.

**JDH-421 checks on that session** (route allowlist and first v0.32 start).
Record each result in `examples/llm-inference/results/`:

1. Cold start: time from `kubectl apply` to Ready for each InferenceService
   (node, image pull, model download, load), against the 15-minute startup
   probe. If the measured start is close to it, raise the probe in the
   manifest and re-apply: the InferenceServices use the Recreate strategy,
   so the pod is replaced in place and no third GPU node is needed. A change
   to the ConfigMap needs the pods deleted to take effect.
2. `kubectl -n mlops logs <pod> -c kserve-container`: no CUDA or driver
   mismatch (fallback: the `v0.32.0-cu129` image), and for the AWQ model the
   line naming the AWQ linear kernel.
3. Both containers Ready; `kubectl -n mlops logs <pod> -c route-allowlist`
   shows the probe and scrape requests answered 200.
4. From a pod in another namespace
   (`kubectl run -n default probe --rm -it --image=curlimages/curl -- sh`),
   against `http://<predictor-svc>.mlops.svc.cluster.local`:
   `POST /invocations`, `POST /pause` and `POST /tokenize` return 404;
   `POST /v1/chat/completions` returns 401 without the token and 200 with it;
   `GET /health` and `GET /metrics` return 200.
   Then against the pod IP (`kubectl -n mlops get pod -o wide`):
   `curl -m 3 http://<pod-ip>:8000/health` is refused (vLLM is on loopback
   only) and `POST http://<pod-ip>:8080/pause` returns 404.
   All of step 4 needs a deploy with `network_policy=false`: only then do
   the requests reach the pod, so that a 404 is the sidecar's and a refusal
   is vLLM's. Under enforcement, the default, a pod in `default` reaches
   nothing in `mlops` and every request here times out, which proves
   neither. This step has not been run as written; on 2026-12-23 the route
   requests were sent from inside the pod to the sidecar's port instead.
5. `scrapeConfig/monitoring/vllm-inference` is still UP through the sidecar.

**JDH-376 run** (after the checks above): the sweep in
`examples/llm-inference/README.md` against each configuration, two GPU nodes
at a time; one `vllm bench serve` cross-check; results and the summary table
committed on a branch before teardown. That is what ran on 2026-11-29.

**JDH-376, benchmark version 2** (run on 2026-12-31 with three departures:
step 4 ran from the laptop because the Jobs were refused at admission, the
sweeps overlapped with each other and with the start of the autoscaling
checks, and the results were not committed before teardown; the reasons for
each step are in
[ADR-021](../adr/021-benchmark-method-and-its-limits.md)). It needs the two
7B models and nothing else on the GPU pool, so it does not share its GPU
time with the autoscaling checks, which need the 1.5B model on both nodes:
run one, delete its services, then the other.

1. Start the two 7B models first and do the CPU checks while they load:
   `kubectl apply -f kserve-vllm.yaml -l 'mlops.io/bench-config in (shared, bf16, awq)'`.
   Note each GPU node's instance type and spot price. Put the price in
   `GPU_HOURLY_USD` on the two open-loop Jobs in a local copy of
   `bench-job.yaml` before applying them (a Job cannot be edited once
   created), and pass it to the closed-loop sweep as `--gpu-hourly-usd`.

   The alternative, written on 2027-01-02 and not run: serve the same two
   models from S3 with `llm-qwen-bf16-s3` and `llm-qwen-awq-s3`, in place of
   the two above and never beside them (the pool's limit is two GPUs). The
   commands, and the one line to change in each open-loop Job, are in
   `examples/llm-inference/README.md`, "The two 7B models from S3"; stage
   first (JDH-401 step 2 above). A session can say this path worked only
   with all of these kept:

   - the staging run: each model's job duration, and its "Disk before" and
     "Disk after" readings;
   - from each 7B pod, the init container's last log line (files, bytes
     verified, seconds), the container timestamps (`weights-fetch`
     startedAt and finishedAt, then `kserve-container` startedAt) and the
     time to Ready, as in JDH-401 step 6;
   - `AWS_ROLE_ARN` not set in `kserve-container` (JDH-401 step 4);
   - the Hub unreachable from one of the two pods (NetworkPolicy checks,
     step 4);
   - the NAT gateway's `BytesInFromDestination`, Sum per 5 minutes, over
     the stretch where the two GPU nodes start, as in
     `docs/evidence/session-2026-12-31/nat-gateway-bytes.txt`.

   Do not expect that last figure near zero. On 2026-12-31 the stretch was
   42.06 GB with both models from the Hub. Each new node still pulls the
   vLLM image through the gateway: that record infers about 9.7 GB for what
   one node pulled, most of it the image, from timing and not from a list
   of what was fetched. The two models are 20.8 GB by the Hub's sizes, so
   about half of the stretch would remain if the inference holds. That is
   an expectation to test, not a result.

   The vLLM image from the session repository, written on 2027-01-02 and
   not run: no image has been copied to ECR and no node has pulled from it
   ([ADR-023](../adr/023-session-ecr-copy-of-the-vllm-image.md)). It needs
   a deploy with `-f session_image=true`, and it goes with either pair of
   services. The manifests keep `image: vllm/vllm-openai:<tag>`, which is
   what Renovate bumps and what works without the repository; that one
   reference is rewritten when they are applied. Check first that the copy
   step's summary shows the same digest for Docker Hub and for ECR. If the
   step warned or failed, do not rewrite anything: apply the manifests as
   they are.

   ```bash
   ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
   : "${ACCOUNT_ID:?no account id - sign in again (aws sso login --profile mlops)}"
   SESSION_IMAGE="$ACCOUNT_ID.dkr.ecr.eu-west-1.amazonaws.com/mlops-platform-dev/vllm/vllm-openai"
   # The tag must be there before a GPU node is asked for.
   aws ecr describe-images --repository-name mlops-platform-dev/vllm/vllm-openai \
     --query 'imageDetails[].[imageTags[0],imageDigest,imageSizeInBytes,imagePushedAt]' --output text

   # The Hub-path pair: the same apply as above, with the image rewritten.
   sed "s#image: vllm/vllm-openai:#image: $SESSION_IMAGE:#" kserve-vllm.yaml \
     | kubectl apply -f - -l 'mlops.io/bench-config in (shared, bf16, awq)'

   # Or the S3 pair: both substitutions in one sed.
   kubectl apply -f kserve-vllm.yaml -l mlops.io/bench-config=shared
   sed -e "s/ACCOUNT_ID/$ACCOUNT_ID/" -e "s#image: vllm/vllm-openai:#image: $SESSION_IMAGE:#" \
     kserve-vllm-s3.yaml | kubectl apply -f - -l 'mlops.io/bench-config in (bf16-s3, awq-s3)'
   ```

   The rewrite changes three lines in each file, one per service (tried on
   the files, not on a cluster). Every later apply of a service in the
   session needs the same rewrite, or the Deployment goes back to the
   Docker Hub reference. The image is not signature-verified from either
   registry: that the two digests are equal is the integrity claim.

   A session can say this path worked only with all of these kept. From
   ECR the `imageID` and the pull event carry the registry host, which
   begins with the account id: mask it as `<account>` before saving, as
   the captures of 2026-12-31 were
   ([record](../evidence/session-2026-12-31/README.md), "How the captures
   were made"). A pattern of twelve digits also hit two other ids there,
   so look at what it changed.

   - the copy step's log: the skopeo version, the tag, both digests and the
     seconds the copy took;
   - the `aws ecr describe-images` output above;
   - each vLLM pod's `imageID`, which must name the ECR repository and
     the digest the copy step printed:

     ```bash
     kubectl get pods -n mlops -l serving.kserve.io/inferenceservice \
       -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[?(@.name=="kserve-container")].imageID}{"\n"}{end}'
     ```

   - the kubelet's "Successfully pulled image ... in ..." event for the
     vLLM image on each new node, beside the pulls from Docker Hub on
     2026-12-31: 4m46.358s and 4m47.966s for 9205781514 bytes
     (`docs/evidence/session-2026-12-31/predictors-ready.txt`);
   - the NAT gateway's `BytesInFromDestination`, Sum per 5 minutes, around
     each GPU node start, as in
     `docs/evidence/session-2026-12-31/nat-gateway-bytes.txt`.

   What to expect, none of it measured. The byte count around a node start
   comes near zero only if the weights also come from S3: with the
   Hub-path pair the weights still cross the gateway, 20.8 GB by the Hub's
   sizes. The token and manifest requests to ECR still cross it, and so do
   the other images a new node pulls. The pull time may not fall much:
   unpacking a 9.2 GB image is part of it, and no capture separates the
   download from the unpacking.
2. Record the NVIDIA driver version (580.178.04 on 2026-11-29, 580.196.11
   on 2026-12-31):
   `kubectl -n mlops exec <pod> -c kserve-container -- nvidia-smi --query-gpu=driver_version,name --format=csv`
3. The closed-loop sweep again for both models, as in the README, so the
   numbers can be set beside those of 2026-11-29. It still goes through a
   port-forward: there is no Job for it. Watch bf16 at 512:256 and
   concurrency 8, the point that stalled for one round that day. If it
   stalls again, note the time and look at the port-forward's output and the
   predictor log before going on.
4. The open-loop sweeps, from inside the cluster. No Job has run from the
   image at `f7be71f`, which all six now use: for the first one of the
   session, record the admission evidence of JDH-400 step 3 again (the
   policy is Ready and the Job's image is rewritten to a digest):
   ```bash
   kubectl apply -f bench-job.yaml -l mlops.io/bench-run=open-bf16
   kubectl apply -f bench-job.yaml -l mlops.io/bench-run=open-awq
   kubectl logs -n mlops -f --timestamps job/llm-bench-open-bf16
   ```
   Each takes 25 to 30 minutes. The two aim at different predictors, on
   different nodes, from separate client pods, so they can run at the same
   time (reasoned, not tried as Jobs); nothing else may call either model
   meanwhile. Do not fall back to a laptop and a port-forward for these: on
   2026-12-31 three levels were spoiled on that path. vLLM sat idle and was
   then handed 20 to 32 requests at once, and one level ran 38 s past its
   arrivals (session record, finding 3; where the requests were held was
   not established).
   Take the board screenshot while they run. Save both documents from each
   log before deleting the Job:
   ```bash
   kubectl logs -n mlops job/llm-bench-open-bf16 > /tmp/open-bf16.log
   sed -n '/^--- run.json ---$/,$p' /tmp/open-bf16.log | tail -n +2 > results/bf16-open.json
   sed -n '/^--- run.md ---$/,/^--- run.json ---$/p' /tmp/open-bf16.log | sed '1d;$d' > results/bf16-open.md
   ```
5. Read each report before the nodes go (README, "Open loop"). The sweep has
   found saturation if a level shows requests "not sent", or "in flight end"
   far above the rate times the latency, or goodput falling while the rate
   rises. If the last level still keeps up, it has not: delete the Job, raise
   `ARRIVAL_RATES` and run it again while the model is still loaded. In the
   JSON, `dispatch_lag_p95_ms` must be small next to TTFT, or the client pod
   was the limit and the level does not count.
6. One `vllm bench serve` cross-check at 512:256 and concurrency 8, as in the
   README.
7. Delete the two InferenceServices as soon as the last run ends. Commit the
   results on a branch before teardown. Afterwards, off the cluster:
   `results/README.md`, `FINDINGS.md`, the chart, ADR-021 and the list of
   what has run in `docs/architecture.md`.

Lessons from the 2026-11-29 session:

- Start the vLLM models first and run the CPU checks while they load: node
  launch to Ready was 8 min 37 s and 11 min 05 s for the two 7B models.
- If a pod is stuck Terminating on a GPU node that is being replaced (it was
  mid image pull), force-delete it; the node does not go until it does, and
  the spot quota stays taken until the instance has shut down.
- Delete the vLLM InferenceServices as soon as the last sweep ends. The GPU
  nodes consolidate away about a minute later (measured before the
  predictors' 45 s wait before stopping).
- Take the board screenshot while the load is running; the panels are 5-minute
  rates. A headless capture stopped at the sign-in page on 2026-12-23. On
  2026-12-31 it worked with headless Chrome through a port-forward to the
  Grafana Service and a Basic `Authorization` header built from the
  `prometheus-grafana` Secret in the environment, never printed (how it was
  done is not in a capture). Before the
  teardown, also save the series behind the panels from the Prometheus API
  and any pod log still wanted from Loki: both go with the cluster.
- Sign in again (`aws sso login --profile mlops`) before the teardown even if
  the AWS CLI still answers: it runs on cached role credentials after the SSO
  token has expired, and Terraform does not.
- The day cost 5.74 USD, and the GPUs were 0.87 USD of it. NAT gateway data
  (68 GB) and regional transfer were 4.04 USD; the breakdown is in
  `docs/evidence/session-2026-11-29/README.md`. Read the NAT gateway's
  CloudWatch metrics during the next session to see which pulls cause it.

Lessons from the 2026-12-31 session:

- Set `KUBECONFIG` (and `AWS_PROFILE`) in every command and in every script
  of the session, not once in a shell. A script started without them uses
  the laptop's default context, which may be another cluster.
- Sweeps and the teardown run longer than a terminal tool's time limit:
  start them detached with their output in a file, and do not edit a shell
  script while it is running.
- Check the image a Job pins against the signature policy before the session
  (`scripts/test-image-admission.sh`), not with `kubectl apply` on the
  cluster.
- Keep the network steady for the teardown, or run it from CloudShell. If
  the link drops during `terraform destroy`, Terraform writes
  `errored.tfstate` in the environment directory and leaves its lock:
  check that no Terraform process is running, `terraform force-unlock` the
  lock this machine holds, `terraform state push errored.tfstate`, then
  `terraform destroy -auto-approve` there and the sweep below by hand.
  That day `destroy-aws.sh` could not pick up the half-finished destroy:
  its rerun stopped after the banner without a message, probably because
  the state had no outputs left. It now takes the cluster name and region
  from the state's outputs, then from `CLUSTER_NAME` and `AWS_REGION`,
  then from its defaults, and says so whenever it stops. The unit tests
  show only that it then reaches its preflight, against stub commands; a
  rerun that goes on to destroy what is left has not been run.
- A first deploy failed on a rate limit from `public.ecr.aws` (429 on the
  Karpenter chart) that day, as it had on 2026-12-22. A rerun of the failed
  job passed this time, and a second dispatch did on 2026-12-22. The deploy
  job now logs in to `public.ecr.aws` before Terraform, so its pull is not
  anonymous, and the plan job it waits for does the same when it can. The
  login has not run in a session yet, and it needs two actions on the deploy
  role (bootstrap stack, applied by hand): without them the deploy job
  stops at the login step, before anything is created, and the plan job
  warns and pulls anonymously. If the chart pull still fails, rerun the
  failed job.

## Evidence

Commit results on a branch and open a PR before teardown (`main` rejects
direct pushes): benchmark output under `examples/llm-inference/results/`, plus
startup times, kernel lines and the session's cost. Screenshots go under
`docs/evidence/`. Whatever is read live and
matters goes into a file at the time: the Kyverno failure breakdown (check 4
above), Karpenter log lines, the Prometheus target list with the workloads up.

## Teardown

There is no CI destroy action; the teardown runs locally (or in CloudShell)
with cluster API access and the Terraform release CI pins (`TERRAFORM_VERSION`
in `.github/workflows/ci-cd.yaml`).

Right before the teardown, sign in again and confirm cluster access. Both go
stale during a session: the SSO session lasts about an hour, and the proxy
client may have come back on.

```bash
aws sso login --profile mlops
export AWS_PROFILE=mlops AWS_REGION=eu-west-1 KUBECONFIG=$(mktemp)
aws eks update-kubeconfig --name mlops-platform-dev --kubeconfig "$KUBECONFIG"
kubectl get nodes          # must answer, not "connection reset by peer"
cd infrastructure/terraform/environments/aws/dev
terraform init -reconfigure \
  -backend-config="bucket=mlops-platform-tfstate-183590992229" \
  -backend-config="key=mlops-platform/dev/terraform.tfstate" \
  -backend-config="region=eu-west-1" \
  -backend-config="use_lockfile=true" \
  -backend-config="encrypt=true"
cd -
./scripts/destroy-aws.sh --force
```

Re-initialise first: an environment directory initialised with
`-backend=false` (offline validation does this) destroys an empty local state.
See [teardown.md](teardown.md) for what the script does. Its preflight stops
before changing anything if Terraform cannot read the state (an expired SSO
token), if the cluster exists but the state is empty, or if the cluster API
does not answer. If `terraform destroy` fails twice, the script exits non-zero
without its final sweep and verification; fix the cause and run it again.

It took 15 minutes on the first dry run (including six orphaned EBS volumes
from persistent volume claims) and 12.5 minutes on the clean cycle.
teardown.md's 30 to 45 minutes allows for a wedged namespace or a retry.

## Sweep

Each count should be `0`, the only bucket should be the state bucket, and the
dev state should hold no resources. The VPC and ECR repository counts assume
nothing else lives in the account. The ECR line matters after a deploy with
`session_image=true`: a repository left behind is billed for what it stores.

```bash
export AWS_PROFILE=mlops AWS_REGION=eu-west-1
aws ec2 describe-instances --filters Name=instance-state-name,Values=pending,running,stopping,stopped --query 'length(Reservations)'
aws ec2 describe-nat-gateways --filter Name=state,Values=pending,available,deleting --query 'length(NatGateways)'
aws ec2 describe-addresses --query 'length(Addresses)'
aws elbv2 describe-load-balancers --query 'length(LoadBalancers)'
# Classic load balancers are a separate API. The platform creates none, but
# without a load balancer controller a Service of type LoadBalancer would get
# one, internet-facing by default.
aws elb describe-load-balancers --query 'length(LoadBalancerDescriptions)'
aws ec2 describe-volumes --query 'length(Volumes)'
aws ec2 describe-network-interfaces --query 'length(NetworkInterfaces)'
aws ec2 describe-vpc-endpoints --query 'length(VpcEndpoints)'
aws eks list-clusters --query 'length(clusters)'
aws ec2 describe-vpcs --filters Name=is-default,Values=false --query 'length(Vpcs)'
aws secretsmanager list-secrets --query 'length(SecretList)'
aws logs describe-log-groups --log-group-name-prefix /aws/eks/mlops-platform-dev --query 'length(logGroups)'
aws ecr describe-repositories --query 'length(repositories)'
aws s3api list-buckets --query 'Buckets[].Name' --output text
(cd infrastructure/terraform/environments/aws/dev && terraform state list | wc -l)
```

Customer-managed KMS keys left in `PendingDeletion` are expected (the module
schedules them on destroy) and cost nothing.

The next day, read the session's cost in Cost Explorer, record it with the
evidence (results file or PR body) and on the Linear issue, and confirm that
days without a session show only S3 and KMS.

## First dry run, 2026-11-01

A CPU-only session over three deploys. The cluster ran from about 16:05 to
18:19 UTC; at the platform's on-demand rates (EKS control plane, two t3.large,
one NAT gateway, db.t3.small, plus an r6a.large for the last hour, public IPv4
and EBS) that is roughly 1 to 1.5 USD. Cost Explorer reports by day, so this
session is inside the 2026-11-01 figure below together with the clean cycle.

The findings, fixed in #121, #122 and #123:

| Failure | Cause | Fix |
|---|---|---|
| Stage 1: `KMSKeyNotAccessibleFault` creating the MLflow RDS instance | RDS describes `aws/secretsmanager` as the caller for managed master passwords; the deploy role may only use `Project`-tagged keys (JDH-404) | RDS uses the platform key for the secret and Performance Insights; deploy role regains `kms:DescribeKey` (#121) |
| EKS console "Unauthorized" for the SSO admin role | The access entry for `:root` covers only the root user | IAM Identity Center admin role gets a cluster-admin access entry (#121) |
| ArgoCD application controller `OOMKilled` | 512Mi too small for the cluster cache on first sync | 1Gi request / 2Gi limit (#122) |
| Kyverno rejected `add-default-networkpolicy` | Kyverno 1.19 admits generate rules only when the submitter has Kubernetes RBAC for the generated kind; the CI role is an admin via an EKS access policy | Policy moved to the ArgoCD baseline, CREATE only, excluding namespaces the baseline already covers (#122) |
| Baseline stuck `OutOfSync` | Server-side defaults (Kyverno `signatureAlgorithm`, ScrapeConfig relabel `action`) | Ignored or written out in Git (#122) |
| MLflow `OOMKilled` | 512Mi too small for MLflow 3.16 with two workers | 1Gi request / 2Gi limit (#123) |
| MinIO `ImagePullBackOff` | Upstream MinIO images are no longer publicly pullable | Argo artifacts moved to an S3 bucket via IRSA; MinIO removed (#123) |
| Local `kubectl` connection resets | A proxy client on the laptop blocks the EKS API endpoint (a workstation issue, not a platform defect) | Proxy client off for the session (this runbook) |

The exit criterion for JDH-409 is one clean up-and-down cycle from empty
state with these fixes in place.

## Clean cycle, 2026-11-01

One deploy from empty state with #121, #122 and #123 on `main` (run
41337338974), dispatched at 18:34 and green at 19:07 UTC: 33 minutes. The
four live checks passed (baseline Synced and Healthy, no pod failures, event
bus pods up, MLflow 1/1), and a workflow wrote its output artifact to the S3
bucket through IRSA. The only unrequested node was the r6a.large for the Loki
chunks cache (JDH-418).

The first teardown attempt (19:11 UTC) failed. The SSO session had expired at
18:44; the AWS CLI kept working on role credentials it had cached earlier, but
Terraform's SDK could not refresh the token, so both `terraform destroy`
attempts failed on credentials. The script carried on regardless: its
Kubernetes phase had already removed the Kyverno policies, the webhooks and
the ArgoCD baseline Application, and its AWS phase ran against a live
platform. The cluster stayed up overnight until a fresh sign-in and a second
run (03:14 to 03:26 UTC on 2026-11-02) destroyed 189 resources and swept clean.
The re-sign-in step above and the script's preflight came out of this.

The JDH-409 exit criterion (one clean up-and-down cycle from empty state) is
met, with the teardown completing on its second run. The platform ran about 9
hours instead of 40 minutes.

Cost Explorer (unblended, read on 2026-11-13, still flagged as estimates by
AWS) for 2026-11-01 (the dry run, the clean cycle and the cluster left up
overnight) and 2026-11-02 (the teardown at 03:26). Daily totals are rounded
from the exact amounts; the "of which" lists omit lines under a cent:

| Day | Total | Of which |
|---|---|---|
| 2026-11-01 | 5.28 USD | EC2 other (NAT, EBS, IPv4) 1.56, EC2 compute 1.40, tax 1.21, EKS 0.71, RDS 0.27, KMS 0.08, VPC 0.04 |
| 2026-11-02 | 1.37 USD | EC2 compute 0.61, EKS 0.34, EC2 other 0.21, RDS 0.14, KMS 0.04, VPC 0.02 |
| 2026-11-03 to 2026-11-12 | 0.03 USD per day | KMS; the S3 state bucket and the DynamoDB lock table are below a cent together (2026-11-13 was a partial day when read) |

The two days come to 6.64 USD, 5.43 USD before tax, inside the 5 to 6.5 USD
estimated on the Linear issue (JDH-409) from about 11 cluster-hours at the
platform's on-demand rates. Every day after the teardown shows KMS and
sub-cent state storage only, which is the confirmation the Sweep section
asks for.
