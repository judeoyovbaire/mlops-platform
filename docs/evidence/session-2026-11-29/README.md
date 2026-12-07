# Burst session 3, 2026-11-29: first GPU session on the vLLM v0.32 path

Deploy run [46224178720](https://github.com/judeoyovbaire/mlops-platform/actions/runs/46224178720)
from `main` at `bdb73cf`, dispatched 04:17 UTC, cluster up 04:46 UTC (29 minutes),
torn down by 05:54 UTC: about 1 hour 37 minutes from dispatch to an empty account.
Two spot g5.xlarge GPU nodes ran from 05:03 to about 05:36 UTC. Account
183590992229, eu-west-1.

Most figures below have a file in this directory. What was read live and only
kept in the session transcript is in `session-terminal-excerpts.txt`, and the
rows that rest on it say so.

## What was proven

| Ticket | Result | Evidence |
|---|---|---|
| JDH-376 benchmark | Three models swept, 1,080 timed requests, 0 errors; cross-check against `vllm bench serve` within 3% | `examples/llm-inference/results/` |
| JDH-399 GPU observability | DCGM exporter 2/2 on the Karpenter GPU nodes; `vllm:` series carry the `inference_service` label of the vLLM scrape; Karpenter price and node-label series exist; the five alerts report `health=ok`; the board shows live data | `dcgm-exporter.txt`, `gpu-observability-series.txt`, `llm-serving-board.png`; target list in `session-terminal-excerpts.txt` |
| JDH-421 route allowlist and first v0.32 start | Unauthenticated vLLM routes answer 404 through the sidecar; vLLM's own port refuses on the pod IP; both 7B models Ready inside the startup probe; Marlin kernel for AWQ | `route-allowlist-checks.txt`, `vllm-cold-start.txt` |
| JDH-425 transformer with a bare model | v2 request through the transformer returns `setosa`, `virginica` | `transformer-bare-model-request.txt`, `transformer-inferenceservice-applied.yaml` |
| JDH-417 Kyverno metrics | Four Kyverno targets UP; `KyvernoPolicyViolations` is `health=ok` and firing (23 alerts) | `prometheus-targets.txt`, `gpu-observability-series.txt`; series counts in `session-terminal-excerpts.txt` |
| JDH-429 metrics-server | `kubectl top nodes` answers; all five HPAs report CPU utilisation; the champion's HPA is min 1, max 3 | `milestone-f-checks.txt` |
| JDH-432 pipeline follow-ups | `hf-pretrained` 4/4 with a 247 MB artifact and no `cache/` entry; deploy-model dispatch 46227553549 green on the 3.18.0 client | `milestone-f-checks.txt` |
| JDH-418 observability values | 24 pods in `monitoring`, all Running; Alloy 7/7 as uid 473 with `system-node-critical`. Loki ran as `loki-0` with no cache pods (read live) | `milestone-f-checks.txt`, `session-terminal-excerpts.txt` |
| Renovate #201 (Argo CD 3.6.3) | `platform-baseline` Synced and Healthy under the new server-side diff | `platform-baseline.txt` |
| Renovate #203 (node AMI, `eks_ami_release` v20261119) | Nodes on Amazon Linux 2023.12.20261118, kernel 6.18.62, NVIDIA driver 580.178.04; vLLM v0.32.0 starts and serves | `platform-baseline.txt`, `gpu-observability-series.txt`, `vllm-cold-start.txt` |
| Renovate #205 (observability charts) | Prometheus scrapes as 3.16.0; at 04:52, before any workload, every target was UP except MLflow | `prometheus-targets.txt`, `route-allowlist-checks.txt` |

## What the session found

1. **The registry policy rejected the vLLM pods.** `restrict-image-registries`
   (Terraform, `modules/aws-platform/kyverno.tf`) does not admit
   `docker.io/nginxinc`. The InferenceServices applied and only their
   Deployments were denied. The sidecar now comes from
   `quay.io/nginx/nginx-unprivileged` (same tag), and
   `tests/unit/test_examples_use_admitted_registries.py` checks example images
   against the policy.
2. **Karpenter launched a g5.2xlarge.** The pod fits a g5.xlarge, but the pool
   offered xlarge, 2xlarge and 4xlarge and EC2's fleet picked 2xlarge. That
   took the whole 8-vCPU spot quota: the second node failed with
   `MaxSpotInstanceCountExceeded`, and each failure marks the offerings
   unavailable for three minutes. Fixed live by adding
   `karpenter.k8s.aws/instance-size In [xlarge]` to the NodePool; the same
   change is in `karpenter.tf`, where it has not been applied by Terraform
   yet. Replacing the node cost 13 minutes, most of it waiting for the
   g5.2xlarge to finish shutting down (a pod stuck Terminating mid image
   pull had to be force-deleted first). Log lines in
   `session-terminal-excerpts.txt`.
3. **The board's cost and token panels were double.** OpenCost publishes its
   own `kube_node_labels`, so the price join counted each GPU node twice
   (2.88 instead of 1.44 USD/hour). A legacy pod scrape job in the Prometheus
   Helm values produced a second copy of every `vllm:` series without the
   `inference_service` label, which the "All" selection included. Both are
   fixed in the dashboard and the values file. `llm-serving-board.png` is the
   fixed board, loaded into Grafana by hand during the session and rendered
   through a public view (which cannot resolve the template variable, so the
   InferenceService filter is fixed to all services).
4. **Transformer pods were a DOWN target** on the MLServer ScrapeConfig (their
   container is also named `kserve-container`, nothing listens on 8082). Now
   dropped by the `component` label. With the legacy job gone too, nothing
   scrapes transformer pods.
5. **JDH-430 is not fixed.** The Host relabel works (403 became 404), but the
   MLflow server has no `/metrics`: it runs without `--expose-prometheus`.
   `MLflowDown` fires for that reason.
6. **JDH-431 is not fixed.** `eventbus-default-stan-1` is bound to a volume in
   eu-west-1a, where the one general node was at 93% CPU requests, so
   Karpenter still added a c6a.large before any workload ran.
7. **`DCGM_FI_DEV_XID_ERROR` has no series until an XID occurs**, so
   `GPUXidError` evaluates on an empty result. Healthy, but unproven.
8. **One benchmark point is off** (bf16, 512:256, concurrency 8): one round
   stalled, cause not found. Not rerun; flagged in the results.
9. **`KyvernoPolicyViolations` was firing** with 23 alerts: 23 of the 143
   policy-result series had `rule_result="fail"`. Which resources fail which
   rule was not looked at before teardown.
10. **The teardown script stopped inside its own verification** (exit 254).
    Terraform had destroyed all 203 resources and the first four checks had
    passed; the next check, `aws sqs get-queue-url` for the Karpenter
    interruption queue, exits nonzero when the queue is gone and `set -e`
    ended the script. Fixed with `|| true`. The remaining checks and the
    runbook sweep were run by hand: no cluster, instances, NAT gateways,
    Elastic IPs, load balancers, volumes, network interfaces, RDS instances
    or snapshots, non-default VPCs, secrets, log groups, backup vaults or
    instance profiles; the only bucket is the state bucket; the dev state
    holds 0 resources and no `.tflock`.

## Timeline (UTC)

| Time | Event |
|---|---|
| 04:17 | deploy dispatched |
| 04:46 | deploy green; baseline Synced and Healthy |
| 04:49 | vLLM models applied; Deployments denied by the registry policy |
| 04:50 | re-applied with the quay.io sidecar; Karpenter launches a g5.2xlarge, second node fails on the spot quota |
| 04:51 | NodePool restricted to xlarge; g5.2xlarge deleted |
| 05:03 | two g5.xlarge launched |
| 05:11 / 05:14 | AWQ / bf16 Ready |
| 05:15 | route-allowlist checks; sweeps start (bf16 and AWQ in parallel) |
| 05:21 | AWQ sweep done; `vllm bench serve` cross-check |
| 05:22 | AWQ replaced by the 1.5B model on the same node (Ready 05:24) |
| 05:34 | bf16 and 1.5B sweeps done; vLLM services deleted |
| 05:39 | teardown started (`scripts/destroy-aws.sh --force`, Terraform 1.17.2) |
| 05:54 | Terraform destroy complete (203 resources); script exits in verification; hand sweep clean |

## Cost

Cost Explorer for 2026-11-29 (unblended, read on 2026-12-07, final): **5.74
USD**. A day without a session costs 0.03 USD, and November came to 17.48 USD
in total.

| Line | USD | Usage |
|---|---|---|
| NAT gateway, data processed | 3.28 | 68.2 GB |
| GPU nodes (spot) | 0.87 | g5.xlarge 1.09 h (0.79), g5.2xlarge 0.07 h (0.09) |
| Regional data transfer (between zones) | 0.77 | 76.9 GB |
| t3.large (general nodes) | 0.32 | |
| EKS control plane | 0.13 | |
| NAT gateway, hours | 0.10 | 2 h |
| c6a.large | 0.09 | |
| EBS gp3 | 0.05 | |
| RDS db.t3.small | 0.05 | |
| Cost Explorer API | 0.04 | |
| KMS | 0.03 | |

Lines under a cent are left out, so the rows come to 5.73 USD.

The GPUs were 15 % of the day. NAT gateway data and regional transfer were
70 %: 4.04 USD. The session of 2026-11-21 put 20.6 GB through the NAT gateway
(0.99 USD of 2.38 USD).

What the 68 GB was has not been measured. The likely bulk is what the GPU
nodes pulled: the vLLM image from Docker Hub on each of three nodes (the pull
on the g5.2xlarge was cut off) and the weights for three models from the
Hugging Face Hub. The 3.9 GB billed as transfer in from the internet does not
account for it; how that line meters traffic behind a NAT gateway was not
checked. The regional transfer is probably mostly the path to the single NAT
gateway, which serves every zone, but at 76.9 GB it is more than the NAT
gateway processed, so not all of it. To settle at the next session: the NAT
gateway's CloudWatch metrics per hour against the timeline above.

The VPC has no endpoints. An S3 gateway endpoint costs nothing and would keep
the S3-staged weights (JDH-401) off the NAT gateway; it would not have changed
this session, where the weights came from the Hub. Image pulls would need a
pull-through cache, which the repository does not have.
