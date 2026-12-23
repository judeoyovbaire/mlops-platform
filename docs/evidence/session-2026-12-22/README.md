# Session 5, 2026-12-22: six version bumps on a live cluster, the real model staged, no GPU again

A burst session on the project's own account (183590992229, eu-west-1),
deployed through the GitHub Actions OIDC role from `main` and checked from a
laptop with the `mlops` SSO profile. Times are UTC.

**No GPU node ran.** Karpenter's requests for a g5.xlarge spot instance
failed from 13:06:53 to 13:57:53, the last before the teardown: 17 failed
launches in its log, each an `InsufficientCapacityError`
(`gpu-capacity.txt`, captured at 14:00; its event list combines similar
events after the ninth, and the Karpenter log has all 17). The spot placement score for g5.xlarge was 1 in all
three zones and the account's on-demand G quota is 0. This is the second
afternoon session in a row without capacity (2026-12-08 was the first); the
one session that got g5 nodes, 2026-11-29, ran at about 05:00. Everything
below ran on the three general nodes, and the one vLLM pod that was applied
was still Pending at 14:00, 53 minutes after it was applied.

| Run | What | Result |
|---|---|---|
| [51058492764](https://github.com/judeoyovbaire/mlops-platform/actions/runs/51058492764) | deploy from `925a23a` | failed in stage 2 (finding 1); stage 1 had finished |
| [51062841842](https://github.com/judeoyovbaire/mlops-platform/actions/runs/51062841842) | the same again | green, 10 min from dispatch |
| [51070241442](https://github.com/judeoyovbaire/mlops-platform/actions/runs/51070241442) | deploy from `48c31c4` (alloy and collector charts) | green, 5 min 33 s from dispatch |

`timeline.txt` has the sequence. `session-terminal-excerpts.txt` holds what
was read from the terminal and not saved at the time; claims below that rest
on it say so. `probes/` has the manifest that was applied. Six versions ran
here for the first time: KEDA 2.21.2, node AMI v20261216, cert-manager
1.22.0, the alloy chart 1.17.0, the opentelemetry-collector chart 0.185.0
and, installed but never scheduled, dcgm-exporter 4.10.0.

## By ticket

| Ticket | Result here | Still open |
|---|---|---|
| JDH-401 part 1, weights from S3 | The real model staged (3.1 GB, digest equal to the pinned one); fetched and verified by the `weights-fetch` image on a CPU pod in 48.2 s | Served by vLLM on a GPU; cold start against the Hub path |
| JDH-400, autoscaling | KEDA 2.21.2 healthy on Kubernetes 1.37, outside its tested range; ScaledObject passes a server dry run | Everything else: needs a GPU |
| JDH-416, node AMI | Managed node group on `1.37.3-20261216` | The Karpenter path and the NVIDIA driver on that release: needs a GPU node |
| JDH-418, observability | Alloy (chart 1.17.0) on every node and logs arriving in Loki; the collector (chart 0.185.0) running; 35 targets up; no Alertmanager delivery alert | GPU alerts against real DCGM series; the collector's batch processor is deprecated |
| dcgm-exporter 4.10.0 (#267) | The chart installs; the DaemonSet carries the 4.10.0 image and the `/healthz` startup probe | Every runbook check: no pod ran |
| JDH-376, benchmark | - | Needs a GPU |

## What was shown

1. **The real model is staged and verifies.** `stage_weights.py` downloaded
   nine files (3,098,971,928 bytes), checked each against what the Hub
   publishes, uploaded them and printed the manifest digest
   `6a3394dc...142d84`, the one pinned in `kserve-vllm-s3.yaml`
   (`weights-staging.txt`). The upload took 22 minutes from the laptop, by
   the object times in the bucket, and did not time out, unlike 2026-12-08.
2. **The `weights-fetch` image fetches and verifies the real model.**
   A CPU pod with the `vllm-weights` ServiceAccount, no API token mounted and
   the service's own resource limits ran the init container from 13:29:20 to
   13:30:08: nine files verified in 48.2 s, exit 0
   (`weights-real-model-cpu-pod.txt`). On 2026-12-08 this ran against a test
   manifest of eight small files. The image is this repository's signed one,
   pinned by digest in the manifest; the admitted pod carries Kyverno's
   `kyverno.io/verify-images` annotation with `pass` for that digest
   (`kyverno-verify-images.txt`).
   NetworkPolicy enforcement was off.
3. **KEDA 2.21.2 runs on Kubernetes 1.37**, outside the range KEDA 2.21
   lists as tested (1.34 to 1.36): three pods Ready, the external
   metrics API Available, the operator scraped, the ScaledObject accepted by
   a server dry run (`keda.txt`). The operator restarted once, after its
   certificate rotation ("exiting so pod can be restarted"), exit code 0.
4. **cert-manager 1.22.0 and the alloy 1.17.0 and opentelemetry-collector
   0.185.0 charts deploy and run** (`platform-baseline.txt`; the last two are
   chart versions, and the collector binary reports v0.167.0 in its log).
   After the third deploy all 35 Prometheus targets were up and Loki was
   receiving lines from the new Alloy, from the two of its four namespaces
   that logged in the three-minute window.
5. **The managed node group runs AMI release `1.37.3-20261216`**, kernel
   6.18.65, kubelet 1.37.3.
6. **`AlertmanagerFailedToSendAlerts` is not firing**, which it was on
   2026-12-08; the receivers were fixed in #245. Eleven alerts were firing at 13:38 (`prometheus-targets.txt`):
   Watchdog, the quota and overcommit warnings of the bare platform, the
   Kyverno audit findings on the vLLM example, and the alerts about the vLLM
   pod that never got a node.

## Findings

1. **A deploy can fail on a public ECR rate limit.** Stage 2 of the first run
   stopped after 28 seconds: Terraform could not fetch the Karpenter chart,
   `public.ecr.aws` answered 429 "toomanyrequests: Data limit exceeded" to
   the runner's unauthenticated request. The second dispatch, two minutes
   later, went through. Not fixed; an authenticated pull would not share the
   anonymous limit.
2. **g5.xlarge spot capacity was not there on two afternoons out of two,
   and nothing checked for it before the deploy.** At 14:00 g5.2xlarge
   scored 3 and g4dn.xlarge 9 (`gpu-capacity.txt`); the pool allows neither.
   A request that accepts any g5 size from xlarge to 8xlarge scored 9 in
   eu-west-1, and g5.xlarge alone scored 1 in five EU regions and 9 in eu-west-2 (London);
   two more regions returned no score (terminal excerpts). The spot quota of 8 vCPU holds two g5.xlarge or one g5.2xlarge
   and nothing larger, and the on-demand G quota is 0. Two quota requests
   were filed at 14:11 and are open: on-demand G and VT to 8 vCPU, spot G
   and VT to 32 vCPU. An earlier spot request to 16 vCPU, from July, is
   closed and the quota is 8; its outcome is not recorded here. The one session with g5 nodes started at about 05:00.
   For the next session: read the placement score before dispatching, and
   start early in the morning.
3. **dcgm-exporter 4.10.0 is on `main` without having run.** #267 was merged
   before the session so that the session would test it, and no GPU node
   came. The runbook checks for it are all still open.
4. **The collector logs that its batch processor is deprecated** (chart
   0.185.0, three lines at start). It still runs.

## Not done: needs a GPU

- JDH-416: the Karpenter node path on v20261216 and the vLLM smoke on its
  NVIDIA driver.
- dcgm-exporter 4.10.0: the JDH-399 checks and the four 4.10 checks.
- JDH-400: the ScaledObject applied for real, scale-out and scale-in
  timings, the failure path, the board screenshot.
- JDH-401: the staged model served by vLLM v0.32 from a local directory,
  cold start against the Hub path, the NetworkPolicy checks with a GPU pod.
- JDH-418: the GPU alerts against real DCGM series.
- JDH-376: the open-loop run and the stalled point.

## Teardown

`scripts/destroy-aws.sh --force` with Terraform 1.17.3, from 14:01:42 to
14:17:14: 15 minutes 32 seconds, one pass, exit 0. Terraform destroyed 155
resources after the script's Kubernetes cleanup, and the script's
verification passed (`teardown.txt`). The sweep is clean
(`teardown-sweep.txt`): no instance, NAT gateway, address, load balancer,
volume, network interface, VPC endpoint, cluster, VPC, secret or log group;
only the state bucket; the dev state holds no resources and no lock object is
current. The cluster existed from stage 1 of the first run, which started at
12:37, to the teardown: about 1 h 40 min. The weights bucket and the staged
model went with it; the bucket is per-session.

## Cost

**0.96 USD** for the session, out of 1.00 USD billed to the account for
2026-12-22 (Cost Explorer, unblended, read 2026-12-23 19:24 UTC, still marked
estimated). The other 0.035 USD is the KMS key that outlives sessions. No
GPU instance was launched.

| Item | Usage billed | USD | Share |
|---|---|---|---|
| t3.large nodes | 4.00 h | 0.365 | 38 % |
| NAT gateway, data | 4.54 GB | 0.218 | 23 % |
| EKS control plane | 1.44 h | 0.144 | 15 % |
| NAT gateway, hours | 3 h (part hours count whole) | 0.144 | 15 % |
| Data transfer between zones | 5.75 GB | 0.057 | 6 % |
| EBS volumes and public addresses | | 0.029 | 3 % |
| S3 requests and storage | | 0.004 | under 1 % |

The NAT gateway is over a third of the bill (0.36 USD), in a session with
three deploy runs, one of which failed in stage 2, and no GPU workload. Its
traffic was not captured this time, so what the 4.54 GB was is not known. The
whole breakdown by usage type is in `cost-by-usage-type.txt`.
