# Session 7, 2026-12-31: the 7B benchmark again with an open loop, the drain on scale-in, and three things that broke

A burst session on the project's own account (eu-west-1), deployed through
the GitHub Actions OIDC role from `main` at `3873ba4` with `network_policy`
ticked, and checked from a laptop with the `mlops` SSO profile
(`deploy-runs.txt`; the `network_policy` input was read from the dispatch
command and is not in a capture). Times are UTC, except the klog lines in
the port-forward logs and `kubectl describe` output in
`autoscaling-scale-in.txt`, which are local time, one hour ahead.
NetworkPolicy enforcement was on for the whole session
(`networkpolicy-and-weights-sa.txt`).

Three GPU spot instances ran, never more than two at once, all g5.xlarge:
two in eu-west-1a from 18:36:55 and one in eu-west-1b from 19:53:38
(`gpu-nodes.txt`, `karpenter-log.txt`). The capacity check before dispatch
read 9 for the region (`gpu-capacity.txt`). The price used in every run
document is 0.6596 USD per hour, the eu-west-1a spot price in
`gpu-nodes.txt`; the third node was in eu-west-1b, listed at 0.6268.

| Run | What | Result |
|---|---|---|
| [53014781586](https://github.com/judeoyovbaire/mlops-platform/actions/runs/53014781586), attempt 1 | deploy, created 18:12:24 | stage 1 green at 18:28:00; stage 2 failed after 26 s (finding 2) |
| the same run, attempt 2 | failed job rerun at 18:29:14 | green at 18:35:30, 23 min after the dispatch |

The step times are in `deploy-runs.txt`, read from the GitHub API after the
session.

How the captures were made, and where they differ from what was on screen:

- The account id is masked as `<account>` and the local work directory as
  `<session-workdir>`. The masking pattern also hit two ids that contain
  twelve digits: an instance id in `karpenter-log.txt`, restored from
  `autoscaling-scale-out.txt` and the unmasked tail, and a volume id in
  `teardown.txt`, which stays masked.
- `kubectl get nodeclaims -o wide` in `autoscaling-scale-out.txt` is cut at
  175 columns, and the pod-watch timestamps in `autoscaling-pod-watch.txt`
  end in a literal `.3NZ` (a `date` format the laptop does not support); the
  seconds are right.
- `teardown.txt` holds the phase and error lines of three runs, not the full
  output, and the laptop's user and host name in the lock record are
  replaced.
- `teardown-sweep.txt`'s last line counts every KMS key in any state; it was
  first written with a wrong label and relabelled the same evening.
- `deploy-runs.txt` was written after the teardown, at 22:56.
- One port-forward log of a failed start (finding 7) was left out: it named
  a cluster that is not this project's.
- `predictors-ready.txt` was rewritten from the pod conditions after the
  first capture command failed on the client.
- The repository's hooks trimmed trailing whitespace in eleven captures and
  added a final newline to `prometheus-series.json`.
- Nothing in this record was read from the terminal without being saved,
  except where it says so.

## Status after the session

| Item | Shown | Still open |
|---|---|---|
| JDH-376, benchmark | Closed-loop sweep on both 7B models again; an open-loop sweep past saturation on both; `vllm bench serve` on both | The open loop ran from the laptop, not in the cluster (finding 1), and three BF16 levels are spoiled (finding 3); repeats, a shared-prefix workload, output quality |
| JDH-400, autoscaling | The four runs again with the 45 s drain: 0 of 4,000 failed across the scale-in; `kubectl describe hpa`; board screenshots; the series behind the board as a file | The failure path was not repeated; the cold scale-out took longer than on 2026-12-23 (finding 5) |
| Drain before stop (#290) | KServe passes the wait and the grace period to the Deployment; a removed pod stays up about 46 s | - |
| `InferenceServiceNotReady` at 15 minutes (#293) | Pending for 8 minutes during the scale-out, cleared without firing | A replica that waits for capacity past 15 minutes has not been seen |
| JDH-418, observability | The five GPU and vLLM rules evaluate on live series; `VLLMRequestsQueued` very probably fired on a real queue (item 10); the board as ArgoCD syncs it, captured headless | No capture of a GPU or vLLM alert in the firing state; `GPUXidError` was not looked at beyond `health=ok` |
| `KyvernoPolicyViolations` | Fired on a real refusal (finding 1) | - |
| JDH-401, weights | The `vllm-weights` ServiceAccount listing; bench Jobs reaching a predictor under enforcement | The staged path was not used this session; node-local cache; the 7B models on S3 |
| NVIDIA driver on the pinned AMI | 580.196.11 on A10G, AMI `ami-085db8943e6af146d` (`nvidia-driver.txt`) | - |
| Dependency updates merged since 2026-12-23 | argo-cd 10.20.14 and opencost 2.5.37 deployed (`platform-checks.txt`). The kubectl provider v3 and the EKS module update were in the same apply; their versions are not in a capture | - |

## What was shown

1. **Deploy and baseline.** `platform-baseline` Synced and Healthy at
   18:36:16, every pod Running, 26 NetworkPolicies, no Karpenter node
   (`baseline.txt`). Chart versions are in `platform-checks.txt`, with KEDA's
   three pods (the operator and the metrics server had each restarted once,
   as on 2026-12-23) and APIService, the `verify-image-signatures` policy Ready,
   and dcgm-exporter 4.10.0 Ready on both GPU nodes with its health listener
   on 9401.
2. **GPU nodes in under a minute, 7B models in under nine and under eleven.** The two
   predictors were applied at 18:36:46. Both NodeClaims were launched at
   18:36:55 and registered at 18:37:17 and 18:37:18. AWQ was Ready at
   18:45:28 and BF16 at 18:47:38, 8 min 37 s and 10 min 48 s after their
   pods were created; the containers started at 18:42:31, so about five
   minutes of that is the image pull (`predictors-apply.txt`,
   `predictors-ready.txt`).
3. **The drain settings reach the pods.** Both Deployments KServe created
   carry `terminationGracePeriodSeconds: 75` and a 45 s `preStop` sleep on
   both containers (`drain-fields.txt`). When `llm-qwen-awq` was deleted at
   19:24:44 its pod showed `2/2 Terminating` in four readings up to 19:25:23
   and was gone by 19:25:34 (`swap-awq-to-1p5b.txt`).
4. **Closed loop, both 7B models, no failed request.** 360 requests each
   (`closed-bf16.md`, `closed-awq.md`). Against 2026-11-29
   (`examples/llm-inference/results/bf16.json`, `awq.json`), TPOT p50 is
   within 0.5 ms at every point except BF16 at 2048:256 and 16 clients (56.1
   then, 50.0 now). TTFT is not comparable: the harness measured a 452 and
   495 ms round trip to `/health` through the port-forward, against 100 ms
   that day, and TTFT p50 here is higher by 0.31 to 0.48 s at every point
   but one. The exception is again BF16 at 2048:256 and 16 clients, 2.36 s
   then and 4.26 s now. Throughput carries the link too: with the same
   TPOT, output tokens per second are lower at every AWQ point, by 4 to
   21 %, and at most BF16 points by 2 to 8 %. The
   point that stalled for one round on 2026-11-29, BF16 at 512:256 and 8
   clients, did not stall: 207 output tokens per second against 167.
5. **Open loop, both 7B models, to saturation** (`open-awq.md`,
   `open-bf16.md`; eight rates, 180 s of Poisson arrivals each, 512:256).
   AWQ was close to its limit at 4 requests per second (3.74 sent, 3.52
   replied inside the window, 39 in flight at the end, TTFT p50 0.71 s, p95
   2.09 s) and past it at 6: 256 requests in flight, 70 not sent, TTFT p50
   29 s; it replied at 4.27 per second at 6 and at 8 alike. BF16 was close
   to its limit at 2 (2.11 sent, 1.91 replied, 35 in flight at the end,
   TTFT p50 0.75 s, p95 5.7 s) and past it at 3: 143 in flight at the end,
   TTFT p50 21 s; it replied at about 2.3 per second at 3 and at 4. Past
   the limit vLLM ran 32 requests, its `--max-num-seqs`, and queued the
   rest (`bf16-predictor-log-open-loop.txt` from 19:36). The harness sent at most 13.6 ms late on the AWQ
   run and 15.8 ms on the BF16 run (`dispatch_lag_max_ms` in the two JSON
   documents), so the client's own scheduling was not the limit; at AWQ's
   last two levels the harness's cap of 256 open requests was, and 70 and
   484 requests were not sent. See finding 3 for the BF16 levels that
   cannot be trusted. The four 7B runs overlapped in pairs on one laptop
   and one link: BF16 closed loop (18:50:21 to 19:05:46) inside AWQ open
   loop (18:49:53 to 19:16:13), and AWQ closed loop (19:16:50 to 19:23:36)
   and AWQ's `vllm bench` inside BF16 open loop (19:16:10 to 19:44:25).
   Different GPUs, the same client path.
6. **vLLM's own benchmark agrees on decode speed.** Inside each predictor,
   24 prompts at 512:256 and concurrency 8: AWQ median TPOT 12.19 ms and
   537 tokens per second, BF16 34.63 ms and 213
   (`vllm-bench-serve-awq.txt`, `vllm-bench-serve-bf16.txt`). The harness
   rows for the same point read 12.0 ms and 483, and 34.3 ms and 207.
7. **Autoscaling runs 1 to 4 on the 1.5B model, no failed request in any.**
   The Jobs ran from `llm-bench:bd714ef`, admitted by digest
   (`autoscaling-setup.txt`).

   | Run | Clients | Replicas | ok / failed | TTFT p50 | TTFT p95 | req/s |
   |---|---|---|---|---|---|---|
   | 1, below target | 16 | 1 | 1760 / 0 | 0.246 s | 0.368 s | 5.9 |
   | 2, across the scale-out | 48 | 1 then 2 | 12000 / 0 | 0.102 s | 3.204 s | 12.2 |
   | 3, two replicas | 48 | 2 | 4512 / 0 | 0.073 s | 0.220 s | 15.0 |
   | 4, across the scale-in | 16 | 2 then 1 | 4000 / 0 | 0.058 s | 0.102 s | 6.3 |

   The run logs are `llm-bench-below-target.txt`,
   `llm-bench-scale-out.txt`, `llm-bench-two-replicas.txt` and
   `llm-bench-scale-in.txt`; `autoscaling-timeline.txt` has the HPA, pods
   and NodeClaims every 15 seconds or so and `autoscaling-chain.log` the
   start of runs 3 and 4. Run 2 was applied at 19:53:12
   (`autoscaling-run2-start.txt`) and its load started at 19:53:21.99
   (`llm-bench-scale-out.txt`). It started from one node on purpose: BF16
   was deleted at 19:45:38 (`delete-bf16.txt`) and run 2 waited until
   Karpenter had removed its node, at 19:52:57. The
   second pod was created at 19:53:34 and the HPA's rescale event is 8 min
   17 s before 20:01:44, so the decision came about 5 seconds after the
   load. The new node registered at 19:54:00 and the second replica was
   Ready at 20:01:30 (`autoscaling-scale-out.txt`).
8. **The drain removed the failures on scale-in.** The HPA went back to one
   replica during run 4; the removed pod was `2/2 Terminating` from 20:20:23
   and `0/2 Completed` at 20:21:09, 46 seconds
   (`autoscaling-pod-watch.txt`, `autoscaling-scale-in.txt`). Run 4 finished
   4,000 of 4,000; on 2026-12-23, before the wait, 7 of 4,000 failed. One
   run each way: it fits the drain and does not prove that seven would have
   failed again without it.
9. **The not-ready alert waits long enough.** `InferenceServiceNotReady` was
   pending from 19:53:39 and inactive at 20:01:39, six pending readings and one inactive in
   `alert-notready-during-scale-out.txt`. With the five-minute wait it had
   before #293 it would have fired at 19:58:39.
10. **Alerts on live series.** At 18:51 the five GPU and vLLM rules and
    `InferenceServiceRestarts` were `health=ok`, and the dcgm-exporter, vLLM,
    Karpenter and KEDA targets were up (`alerts-during-7b-load.txt`).
    `VLLMRequestsQueued` went pending at 19:53:39 and was still pending
    at the 19:58:29 reading, ten seconds short of its five minutes; the
    later readings list pending alerts only and it is not among them. The
    queue on the first 1.5B replica was above zero at every sample from
    19:53:45 to 20:01:45 (`requests_waiting` in `prometheus-series.json`),
    so it will have fired at about 19:58:39 until the second replica
    served. That is inferred: no capture shows it firing.
    `LowGPUUtilization` went pending and was pending at the end
    (`alerts-end-of-runs.txt`). `KubeCPUOvercommit` and
    `KubeCPUQuotaOvercommit` were firing at 18:51, as on 2026-12-23. `KyvernoAuditFindings` fired for the two
    audit policies, as the runbook expects.
11. **The board, captured.** Four screenshots of "LLM Serving on GPU" as
    ArgoCD synced it, taken with headless Chrome through a port-forward:
    `board-7b-sweeps-mid.png`, `board-7b-runs.png`,
    `board-autoscaling-runs.png` and `board-whole-session.png`. The series
    behind the main panels, 18:36 to 20:30 at 15 s, are in
    `prometheus-series.json` with the queries.

## Findings

1. **The cluster refused `llm-bench:f7be71f`, and no image since #229 has a `.sig` tag.** Admission denied
   the open-loop Job at 18:48: `verify-image-signatures` found "no
   signatures" on `llm-bench:f7be71f` (`open-loop-admission.txt`). In the
   registry, every image up to `1de85b2` has a `sha256-<digest>.sig` tag and
   every image from `f89458e` on has none; `f89458e` is #229, which took the
   cosign installer to a new major. (The tag listing was read and not
   saved.) The likely cause is that the newer cosign stores the signature in
   a format the policy does not look for; that was not tested. The
   workflow's own `cosign verify` step passed for these images (the build
   runs are green; not saved here), so CI did not catch it.
   `KyvernoPolicyViolations` fired at 18:49:09, and the failure breakdown
   holds one `enforce` row, this Job (`kyverno-failures.txt`). Consequences
   for this session: the open-loop sweeps ran from the laptop through a
   port-forward, and the autoscaling Jobs ran from `bd714ef`, the image of
   2026-12-23. The policy was not changed.
2. **The first deploy failed on a registry rate limit.** Stage 2 stopped on
   the Karpenter chart: `public.ecr.aws` answered 429, "Data limit
   exceeded", to the runner's anonymous pull. A rerun of the failed job
   passed. (Read from the run's log; not saved here.)
3. **Stalls between the harness and vLLM spoiled three BF16 open-loop
   levels.** The levels at 1, 1.5 and 2 requests per second show TTFT p95
   of 1.4 s, 18.6 s and 5.7 s, and 73 requests in flight at 1.5. The
   predictor's log (`bf16-predictor-log-open-loop.txt`) shows vLLM idle and
   then handed bursts: no request running at 19:29:07 and 19:29:27, 20 at
   19:29:57, 32 at 19:30:07, none at 19:30:17, 32 again at 19:30:27 and
   19:30:57, and 32 with 12 waiting at 19:33:17 after 4 at 19:33:07. By the
   wall-clock times in `open-bf16.json`, counted back from the end of the
   run, the level at 1 ran from about 19:25:56 to 19:29:34, the level at
   1.5 to 19:32:43 and the level at 2 to 19:35:53 (inferred; the harness
   log has no timestamps). The level at 1 took 38 s longer than its
   arrivals while the server was idle, which reads as replies held on the
   way back. All of it is consistent with requests and replies being held
   somewhere between the harness and vLLM: the laptop, the port-forward,
   the API server's tunnel or the sidecar. Which one was not established.
   The AWQ swap, the ScaledObject and autoscaling run 1 all happened in the
   same half hour (19:24:44 to 19:33:05), on another node. So for BF16 the
   figures at 0.25 to 0.75 and the reply ceiling of about 2.3 per second
   at 3 and 4 stand; the three levels between do not. It is also a reason
   to distrust the port-forward for open-loop work in general.
4. **Every TTFT in the 7B results carries the laptop's link.** About 450 to
   500 ms per round trip this evening (item 4). The autoscaling Jobs, inside
   the cluster, measured 7.7 ms (`llm-bench-below-target.txt`).
5. **The cold scale-out was slower than last time.** About 8 minutes from
   the decision to the second replica Ready, against 6 min 18 s on
   2026-12-23. The node came as fast (26 s from pod to node). The rest
   would be image pull and model load on a new node, in another zone this
   time; that is inferred, since the second replica's pod events were not
   saved, and why it was slower was not looked into. Both sessions scaled
   `llm-qwen-1p5b`, which loads from the Hub.
6. **`scripts/destroy-aws.sh` cannot resume a half-finished destroy.** Run
   again after the failure below, it exited 1 sixteen seconds after it started, after its banner and with no
   message (`teardown.txt`). The state had no outputs left by then; the
   likely cause is the pipeline that reads the region from one of them. Not
   yet confirmed by a test.
7. **My own mistakes, kept for the record.** Two starts of BF16's open loop,
   at 19:06 and 19:15, ran without the session's AWS profile and
   kubeconfig. `kubectl` then used the laptop's default context, which is
   another cluster; its sign-in had expired and it refused both calls, so
   nothing was read or changed there. The run started ten minutes late for
   it (`open-bf16-first-attempt.log`; the second start's log was
   overwritten). A script was edited
   while a run was using it: the AWQ open-loop run had printed `done` and
   written both documents, and its log ends with a shell error and `exit
   127` from that edit, not from the harness (`open-awq.log`).

## Not done

- The open-loop sweeps from inside the cluster (finding 1).
- The autoscaling failure path (trigger pointed at a dead port); it ran on
  2026-12-23.
- Serving from staged weights: every model came from the Hub.
- The runbook asks for results to be committed before teardown. They were
  on the laptop and uncommitted when the cluster went.
- The results are not yet in `examples/llm-inference/results/`, and
  `FINDINGS.md`, the charts, `docs/architecture.md`, the example README and
  the runbook still describe the open loop, the drain and the 15-minute wait
  as not run. That is the change after this record.
- The Kyverno policy fix, the teardown script fix and an authenticated chart
  pull are not made.

## Teardown

The workloads were deleted at 20:27:49 (`workloads-deleted.txt`). At 20:31
EC2 listed no g5 instance as pending or running (read and not saved); the
last node had been tainted at 20:30:03 and its NodeClaim was deleted at
20:35:14 (`karpenter-log.txt`). While the AWQ pod drained, Karpenter logged
five "could not schedule pod" errors for the 1.5B pod, 19:24:46 to
19:25:26: the pool was at its two nodes.

`scripts/destroy-aws.sh --force` with Terraform 1.17.3 (the flag and the
version were read and not saved) started at 20:51:47 (`teardown.txt`). Its Kubernetes cleanup passed. During `terraform destroy`
the laptop lost name resolution: the EKS and S3 calls failed with "no such
host", Terraform could not save the state or release its lock, and wrote
`errored.tfstate` locally. The script's retry stopped on that lock and it
exited 1 at 21:18:58, counting 40 entries in the bucket's state, which
was stale. Recovery (the checks and outputs here were read and not saved):
no Terraform process was running; the lock, held by this laptop since 20:53:37, was
released with `terraform force-unlock`; the local state (serial 735, against
733 in the bucket) was pushed with `terraform state push`; the script, run
again, exited after 16 seconds (finding 6); `terraform destroy
-auto-approve` in the dev directory then destroyed the last 21 resources,
complete at 21:25:36. The pushed state listed 32 entries, data sources
among them.

The script's last sweep and verification did not run on that path. Its
orphan cleanup had run once, before the retry, and deleted four EBS volumes
and the cluster's log group. The runbook's sweep at 21:26:01 is clean
(`teardown-sweep.txt`): no instance, NAT gateway, address, load balancer,
volume, network interface, cluster, VPC, secret, log group, instance profile
or SSM parameter; only the state bucket; no entry in the dev state. Its
last line counts ten KMS keys in any state; keys the module scheduled for
deletion are expected, and their state was not read. The cluster existed
from stage 1, which started at 18:15:48, to the teardown: a little over
three hours.

## Cost

Not known yet. Cost Explorer lags by hours; read it on 2027-01-01 and add
the figure and the usage-type breakdown here, as `cost-by-usage-type.txt`.
GPU time, from each launch to the deletion of its NodeClaim, which is later
than the instance's end: 1 h 16 min, 1 h 58 min and 34 min, 3 h 48 min in
all, so 2.51 USD at most at 0.6596 USD per hour.

## Correction, 2027-01-01

Item 4 says output tokens per second are lower "at every AWQ point, by 4 to
21 %". The range is 2 to 21 %: one point, 2048:256 at 16 clients, is 2.2 %
lower (363.2 against 355.3), and the next smallest drop is 6.8 %. Nothing
else in this record was changed.

## Addition, 2027-01-02: cost

The Cost section above says "not known yet". Cost Explorer for 2026-12-31
(unblended, read on 2027-01-02, final): **6.85 USD**
(`cost-by-usage-type.txt`).

| Line | USD | Usage |
|---|---|---|
| NAT gateway, data processed | 2.75 | 57.3 GB |
| GPU nodes (spot g5.xlarge) | 2.32 | 3.55 h |
| t3.large (general nodes) | 0.74 | 8.1 h |
| Regional data transfer (between zones) | 0.34 | 33.8 GB |
| EKS control plane | 0.28 | 2.79 h |
| NAT gateway, hours | 0.19 | 4 h |
| VPC endpoint, hours | 0.10 | 9 h |
| EBS gp3 | 0.09 | |
| KMS | 0.02 | |
| Public IPv4 | 0.01 | |

Lines under a cent are left out, so the rows come to 6.84 USD. The GPU line
is inside the 2.51 USD upper bound above, at 0.655 USD per hour billed.

The GPUs were 34 % of the day and NAT gateway data 40 %. It is the largest
line in each GPU session that has a breakdown: 3.28 USD on 2026-11-29 and
2.44 USD on 2026-12-23 (those sessions' records).

When the data came in is now measured, which the 2026-11-29 record asked
for; what it was is read from the timing, and no capture lists what was
fetched. `nat-gateway-bytes.txt` is the NAT gateway's byte count from
CloudWatch in 5-minute steps: 61.40 GB came in (57.18 GiB; the bill, which
counts in GiB, has 57.26) and 0.14 GB went out. All but 0.02 GB of what
came in is in four stretches:

| UTC | In | What was starting (from the timeline above) |
|---|---|---|
| 18:30 to 18:35 | 3.24 GB | the end of the deploy, before any GPU node |
| 18:35 to 18:50 | 42.06 GB | two new GPU nodes and the two 7B predictors, from 18:36:55; the first two minutes are still the deploy |
| 19:25 to 19:30 | 3.20 GB | the 1.5B predictor on a node that already had the image |
| 19:50 to 20:05 | 12.88 GB | the scale-out: a third node and a second 1.5B replica |

What follows is inference from those times. The third stretch is very
probably the 1.5B weights from the Hub: the pod was created at 19:24:44 on
the node that had run the AWQ predictor, with the same vLLM image, and the
model staged on 2026-12-23 was 3.10 GB. Taking that from the fourth stretch
leaves 9.68 GB, 9.01 GiB, for what the third node pulled before it could
serve, most of it the vLLM image. At the billed 0.048 USD per GiB that is
about 0.43 USD in NAT gateway charges for that node, two thirds of an hour
of the GPU itself. If the first two nodes pulled the same, about 22.7 GB of
the second stretch is left for the two 7B models and the deploy's last two
minutes; no capture gives the models' sizes. Neither a registry cache
inside the VPC nor the S3 weights path was used in this session. Whether
they would keep this traffic off the NAT gateway has not been run.

Nothing else in this record was changed.
