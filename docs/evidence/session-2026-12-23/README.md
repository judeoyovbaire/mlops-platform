# Session 6, 2026-12-23: GPU nodes came; weights from S3, autoscaling and Hub egress block shown on GPU pods

A burst session on the project's own account (183590992229, eu-west-1),
deployed through the GitHub Actions OIDC role from `main` at `49fbb4a` and
checked from a laptop with the `mlops` SSO profile. Times are UTC.

**GPU nodes ran, for the first time since 2026-11-29.** Four spot instances
over the session, never more than two at once: two g5.xlarge in eu-west-1c
and, later, two g5.2xlarge in eu-west-1b (`gpu-nodes.txt`,
`final-state.txt`). This was the first session on the pool widened to three
sizes (#271), the first with the capacity check in the deploy (#269), and an
evening one: the deploy was dispatched at 21:19.

`session-terminal-excerpts.txt` holds what was read from the terminal and not
saved as a capture; claims below that rest on it say so. The captures are
as saved, except that the local work directory is written
`<session-workdir>`, two counts in `networkpolicy-before.txt` are labelled,
`autoscaling-timeline.txt` has a header, and a directory listing of the
work directory was removed from `autoscaling-scale-in.txt`.

| Run | What | Result |
|---|---|---|
| [51440588571](https://github.com/judeoyovbaire/mlops-platform/actions/runs/51440588571) | deploy, capacity gate on | green, 22 min 34 s from dispatch (stage 1: 13 min 19 s, stage 2: 5 min 16 s) |
| [51455776679](https://github.com/judeoyovbaire/mlops-platform/actions/runs/51455776679) | the same with `network_policy` ticked | green, 5 min 36 s from dispatch |

`platform-baseline.txt` is the platform at 21:42: `platform-baseline` Synced
and Healthy, 56 pods and none of them not Running, the GPU pool with its
three sizes and limits. `deploy-runs.txt` has the step times (the run ids are in the table above and
in `deploy-capacity-gate.txt`). Only the 1.5B model ran; the two 7B
models did not.

## Status after the session

| Item | Shown | Still open |
|---|---|---|
| JDH-401, weights from S3 | On a GPU: fetch and verify of the real model, vLLM v0.32 serving it offline, the wrong-digest case, and every NetworkPolicy check including the bench Job | A node-local cache; the admitted-image debug case; the ServiceAccount listing and the `--manifest-only` digest were not saved |
| JDH-400, autoscaling | KEDA scale-out, scale-in and the failure path, four harness runs | The board screenshot and readings; `kubectl describe hpa`; a chart |
| dcgm-exporter 4.10.0 (#267) | The four first-run checks and the JDH-399 series and target checks | The board check (JDH-399 step 5) |
| JDH-416, node AMI | Karpenter GPU nodes on `ami-085db8943e6af146d` (Amazon Linux 2023.12.20261215), vLLM v0.32 starts and serves on its NVIDIA driver | The driver version, and the release name behind that AMI id, were not recorded |
| JDH-418, observability | Four of the five GPU and vLLM alert rules evaluate on real series | `GPUXidError` evaluates on an empty result, as on 2026-11-29 (finding 2) |
| GPU pool, three sizes (#271) | Two sizes launched; limits did not block a second node | g5.4xlarge was never picked |
| Capacity gate (#269) | The step ran in both deploys with the deploy role; the second read 9 (the first passed, its output was not saved) | A low score stopping a deploy has not been seen in CI |
| JDH-376, benchmark | - | The open-loop run, the stalled point, the 7B models again |

## What was shown

1. **The capacity gate works in the workflow.** `ec2:GetSpotPlacementScores`
   was added to the deploy role by a targeted bootstrap apply earlier the same
   evening (one policy, two actions added; the rest of the bootstrap plan was
   left unapplied; terminal excerpts). In the second deploy the step read 9
   for two nodes of the three pool types in all three zones
   (`deploy-capacity-gate.txt`); the first deploy's step passed and its
   lines were not saved. g5.xlarge alone had scored 1 at 19:27 (terminal
   excerpts) and was not read again.
2. **Karpenter launched GPU nodes in under a minute.** Both first NodeClaims
   were Ready 46 and 47 seconds after they were created (`gpu-nodes.txt`).
   Both were g5.xlarge in eu-west-1c, the cheapest of the six offerings
   priced in `autoscaling-scale-out.txt` (0.6617 USD per hour), although that
   type alone had scored 1 two hours before. The
   nodes run AMI `ami-085db8943e6af146d` (Amazon Linux 2023.12.20261215,
   kernel 6.18.65, kubelet 1.37.3) and report one `nvidia.com/gpu` each.
3. **The staged model is served from S3, verified, with no Hub access**
   (`weights-staging.txt`, `weights-gpu-pod.txt`,
   `weights-gpu-requests.txt`). Staging from the laptop took 18 min 23 s,
   upload only: all nine files were already in the work directory, left there
   by the 2026-12-22 session (terminal excerpts), and were kept and verified
   again. It ran over a phone hotspot
   (terminal excerpts) and printed the pinned digest `6a3394dc...142d84`. In the
   pod the init container verified nine files (3,098,971,928 bytes) in
   39.9 s; the image is admitted by digest with Kyverno's `verify-images`
   annotation at `pass`; the Deployment stayed at generation 1;
   a listing of `kserve-container`'s variables filtered to `AWS_` and `HF_`
   (the command is in the terminal excerpts) shows only `HF_HUB_OFFLINE`,
   set to 1. A chat
   completion through the sidecar returned 200 from `qwen25-1.5b`; without
   the key `/v1/models` returned 401, `POST /tokenize` 404, `/health` and
   `/metrics` 200. The requests were sent from inside the pod to the
   sidecar's port, not from another namespace: a probe pod for that was
   refused by the namespace's LimitRange (32Mi requested, 64Mi minimum).
4. **A wrong digest fails closed** (`weights-wrong-digest.txt`): the init
   container exits with "manifest digest is 6a3394dc..., the pinned digest is
   0000..." and restarts, and `kserve-container` never starts.
5. **Cold start, S3 path against Hub path, same model, both on a cold node
   at the same time.** S3: fetch and verify 40 s (21:44:39 to 21:45:19),
   then `kserve-container` started at 21:50:05 and the pod was Ready at
   21:52:03, a load of 1 min 58 s. Hub: started 21:49:10, Ready 21:51:18,
   2 min 08 s including the download. So fetch plus load was 2 min 38 s
   from S3 against 2 min 08 s from the Hub. Before that, `kserve-container`
   took 4 min 46 s (S3, after the init container) and 4 min 52 s (Hub, from
   the pod's containers being startable) to start; that is assumed to be
   the vLLM image pull, which no capture shows. On a warm
   node under enforcement the S3 pod went from deleted to Ready in about two
   minutes: verify 39.4 s, load 1 min 18 s.
6. **An image from a registry that is not admitted is refused as a debug
   container on the vLLM pod**: `kubectl debug --profile=restricted
   --image=busybox:1.37` (the command is in the terminal excerpts, the
   denial in `weights-gpu-requests.txt`) was denied by
   `restrict-image-registries` at `/spec/ephemeralContainers/0/image/`. The admitted-image case was not
   run. The `kserve` namespace runs `kserve/kserve-controller:v0.21.0` and
   `quay.io/brancz/kube-rbac-proxy:v0.18.0`.
7. **dcgm-exporter 4.10.0 passes its first-run checks**
   (`dcgm-exporter.txt`): one pod per GPU node, `1/1` with no restart at 9
   minutes (the runbook says ten) and at the end of the session (71 minutes
   for the oldest);
   liveness and startup on `/healthz`, readiness on `/readyz`, image
   `4.10.0`; the log has `Version=4.10.0` and "HTTP health listener bound"
   on `[::]:9401`. `DCGM_FI_DEV_GPU_UTIL_RATIO` and
   `DCGM_FI_DEV_FB_CAPACITY_BYTES` carry `hostname`, `gpu` and the vLLM
   pod's `pod` and `namespace`; the ratio is between 0 and 1 and the
   capacity is 24,146,608,128 bytes. These were read at 21:53 on idle GPUs,
   before the first load; under load the utilisation reached 1
   (`final-state.txt`). No Prometheus target was down, at 21:53 or at 22:55
   (48 up). The idle framebuffer ratio under vLLM's
   preallocation was 0.884 and the highest seen was 0.893, under the alert's
   0.97.
8. **The GPU and vLLM alert rules are healthy**: `LowGPUUtilization`,
   `HighGPUMemoryUsage`, `GPUXidError`, `VLLMRequestsQueued` and
   `VLLMKVCacheSaturated` all report `health=ok`. Four evaluate on real
   series; `GPUXidError` on an empty result (finding 2).
   `LowGPUUtilization` was pending on the idle GPUs, as it should be.
   Firing at 21:53: `Watchdog`, `KubeCPUOvercommit`,
   `KubeCPUQuotaOvercommit`, `KyvernoAuditFindings` and
   `KyvernoPolicyViolations`; at 22:55 the first, second and fourth.
9. **KEDA scales vLLM out and in** on its first run on a cluster
   (`autoscaling-*.txt`, `autoscaling-timeline.txt`, the four Job logs, and
   the run documents in `examples/llm-inference/results/`). The Jobs use the
   signed `llm-bench` image; run 1's Job shows it rewritten to a digest and
   run 1's pod carries a `verify-images` pass (`final-state.txt`; the pod is
   named in the terminal excerpts). Three KEDA pods were Ready and the
   external metrics API Available; the operator had restarted once, as on
   2026-12-22.

   | Run | Clients | Replicas | ok / failed | TTFT p50 | TTFT p95 | req/s |
   |---|---|---|---|---|---|---|
   | 1, below target | 16 | 1 | 1760 / 0 | 0.246 s | 0.370 s | 5.9 |
   | 2, across the scale-out | 48 | 1 then 2 | 12000 / 0 | 0.089 s | 3.208 s | 12.7 |
   | 3, two replicas | 48 | 2 | 4512 / 0 | 0.076 s | 0.169 s | 14.9 |
   | 4, across the scale-in | 16 | 2 then 1 | 3993 / 7 | 0.058 s | 0.222 s | 6.1 |

   - Scale-out: load started at 22:01:13, the HPA went to 2 at 22:01:21
     (8 s), the NodeClaim was created at 22:01:23 and Ready at 22:02:09,
     and the second pod was Ready at 22:07:39: 6 min 18 s from the decision,
     4 min 06 s of it between the node being Ready and vLLM starting.
     Over run 2 as a whole 85 % of requests met the 1 s TTFT target
     (goodput 10.8 of 12.7 requests per second).
   - Scale-in: run 3 ended at 22:22:28, the HPA went back to 1 at 22:27:30,
     and the second instance was terminated at 22:29:23. Run 4 lost 7 of
     4,000 requests.
   - Failure path, under load at two replicas: with the trigger pointed at
     a dead port from 22:18:13, the HPA read `<unknown>` for about a minute,
     then the ScaledObject showed FALLBACK True, the error counter
     (`sum(keda_scaler_detail_errors_total)`, the capture's "errors" lines)
     rose from 0 to 2 and the replica count stayed 2. Put back at 22:21:08;
     FALLBACK was False by 22:21:31 (`autoscaling-timeline.txt`).
10. **NetworkPolicy enforcement holds with GPU pods**
    (`networkpolicy-*.txt`, `networkpolicy-policyendpoints-mlops.yaml`).
    The second deploy was green where the first flag-on deploy failed on
    2026-12-08, on `eks:DescribeUpdate`; that the call was made this time is
    inferred from the green run. 26 policies, 26 PolicyEndpoints, the STS interface endpoint
    with private DNS. From the restarted S3-path pod: `huggingface.co`
    "Network is unreachable", STS and S3 reached over TLS 1.3, and a
    completion returned 200. From the Hub-path pod the Hub is reached. The
    Hub-path pod restarted and became Ready. A bench Job of 160 requests
    through the Hub-path predictor's Service (ClusterIP 172.20.197.91, listed
    in `allow-bench-egress`; the Job's URL is in the terminal excerpts)
    finished 160 / 0: step 6, which had never run (only its summary line was
    saved). A
    PrometheusRule apply and delete, an InferenceService server dry run and
    the external metrics API each answered in 1 to 3.6 s, with no ten-second
    stall (the hotspot's ping was about 170 ms; terminal excerpts). No target down, and
    `platform-baseline` Synced and Healthy.

## Findings

1. **A pass of the capacity check says nothing about which size comes, and
   the cost figures in the run documents do not follow the node.** The first
   two nodes were the cheapest size. The third and fourth were g5.2xlarge in
   eu-west-1b at 0.9522 USD per hour, when g5.xlarge in 1c was 0.6617 and
   g5.2xlarge in 1c 0.7423 (`autoscaling-scale-out.txt`); the likely reason
   is that EC2 picks on price and capacity, not price alone. The Jobs were
   given one g5.xlarge at 0.6617 for every run, so runs 2 to 4 price one GPU
   while two served: run 3's 0.048 USD per million output tokens is about
   0.117 at the 1.6139 USD per hour the two nodes cost. The run documents
   also name `g5.xlarge` as the GPU for those runs. `llm_bench.py` takes one
   price and one `--gpu` label.
2. **`GPUXidError` is still unproven on 4.10.0.** The rule reads
   `DCGM_FI_DEV_XID_ERROR`, which is in 4.10.0's default list
   (`tests/unit/test_gpu_metric_names.py`). As on 2026-11-29 (finding 7
   there) it had no series, because none exists until an XID occurs. 23 of
   the 26 default names were published (`final-state.txt`); the other two
   missing are `DCGM_FI_DEV_MEMORY_TEMP_CELSIUS` and
   `DCGM_FI_DEV_NVLINK_THROUGHPUT_BYTES_PER_SECOND`. The rule's comment
   "(0 = none)" is wrong: there is no 0-valued series. The rule is healthy
   on an empty result and has never been seen to fire. (The "0 series" for
   `DCGM_FI_DEV_XID_ERRORS` in `dcgm-exporter.txt` is a query for a name the
   rule never used.)
3. **Scale-in cuts off requests in flight**: 7 of 4,000 in run 4. All the
   harness reports is "stream ended without a usage block"; that fits
   streams open on the pod removed at 22:27:30 and is not tied to it by a
   capture. The manifest gives the pod the default 30 seconds to stop.
4. **A removed GPU node's NodeClaim outlives its instance by several
   minutes.** Both times the instance was terminated within two minutes of
   its pod going (21:56:01 after 21:54:34; 22:29:23 after 22:27:30), but the
   NodeClaim stayed listed for about five more, with fresh DaemonSet pods
   Pending against the node's name (`autoscaling-timeline.txt`,
   `autoscaling-run2-start.txt`, `autoscaling-scale-in.txt`). Billing had
   stopped; the listing and "pods not Running" checks are misleading in
   that window.
5. **The first bootstrap plan in weeks held more than the one permission.**
   It also removes ECR, RDS, AWS Backup and other statements that merged
   clean-ups dropped from the repo and nobody applied. Only the two added
   actions were applied (`-target`); the role is still wider than the repo
   says. Apply the rest after a plain deploy and teardown has proven it
   (terminal excerpts).
6. **The SSO token expired during the session** (22:17). The CLI and kubectl
   went on with cached role credentials; a new sign-in was done before the
   teardown, as the runbook says (terminal excerpts).
7. **The laptop's network decides whether a session can start.** On the home
   connection between 3 of 20 and 10 of 18 IPv4 HTTPS connections failed
   (about half on IPv6), with ping and DNS fine and the laptop's proxy client off; the session started only after a switch to a
   phone hotspot (terminal excerpts).

## Not done

- The board screenshot (JDH-399 step 5, JDH-400 step 7): a headless capture
  stopped at Grafana's sign-in page and was not retried (terminal
  excerpts). With it, the board readings of JDH-400 step 4.
- `kubectl describe hpa` (JDH-400 step 7; only the HPA's events were
  saved), and the post-teardown check for a leftover KEDA CRD or APIService
  (step 8; the cluster is gone, so nothing can be left).
- JDH-401: the `vllm-weights` ServiceAccount listing, the
  `--manifest-only` digest, `kubectl get deploy,pod -n kserve` and the
  events check; they were not captured.
- The NVIDIA driver version on the new AMI: not recorded. vLLM v0.32 started
  and served on it.
- JDH-421 step 4 from another namespace and against the pod IP: the route
  checks here were made from inside the pod.
- The admitted-image case for the debug container.
- JDH-376: the open-loop run, the stalled point, the `vllm bench` cross-check
  and the two 7B models.
- A chart of the autoscaling runs.
- The "prepared, not yet run" notes for autoscaling, staged weights, the
  NetworkPolicy path and dcgm-exporter 4.10 in `README.md`,
  `docs/architecture.md`, `examples/llm-inference/README.md` and
  `bench-job.yaml` still said so when this record was written; they were
  updated in the change after it.

## Teardown

The two InferenceServices and the `llm-bench-two-replicas` Job were deleted
at 22:55:42; the other Jobs went with the namespace.
`scripts/destroy-aws.sh --force` with Terraform 1.17.3, from 22:55:58 to
23:18:59: 23 minutes 1 second, one pass, exit 0. Terraform destroyed 157
resources after the script's Kubernetes cleanup, the script deleted three
EBS volumes left by persistent volume claims, and its verification passed
(`teardown.txt`). The sweep at 23:19 is clean
(`teardown-sweep.txt`): no instance, NAT gateway, address, load balancer,
volume, network interface, VPC endpoint, cluster, VPC, secret or log group;
only the state bucket; the dev state holds no resources and no lock object is
current. The three GPU instances EC2 still lists are terminated; the fourth,
`i-0b04cf07cf7909e37`, terminated at 21:56:01, has aged out of the listing.
The cluster existed from stage 1 of the first run, which started at 21:23,
to the teardown: about 1 h 55 min. The weights bucket and the staged model
went with it.

## Cost

Not known yet. Cost Explorer lags by hours; read it on 2026-12-24 and add
the figure and the usage-type breakdown here, as `cost-by-usage-type.txt`.
GPU time, from the launch and termination times: 1 h 26 min of g5.xlarge
(two instances) and 50 min 34 s of g5.2xlarge (two instances).

## Correction, 2026-12-28

The product name of the proxy client on the laptop was replaced by "proxy
client" in finding 7 above and in the 20:16 line of
`session-terminal-excerpts.txt`. Nothing else in this record was changed.

## Addition, 2027-01-02: cost

The Cost section above says "not known yet". Cost Explorer for 2026-12-23
(unblended, read on 2027-01-02, final): **6.22 USD**
(`cost-by-usage-type.txt`).

| Line | USD | Usage |
|---|---|---|
| NAT gateway, data processed | 2.44 | 50.9 GB |
| GPU nodes (spot) | 1.75 | g5.xlarge 1.43 h (0.95), g5.2xlarge 0.84 h (0.80) |
| Regional data transfer (between zones) | 1.04 | 104.1 GB |
| t3.large (general nodes) | 0.44 | 4.88 h |
| EKS control plane | 0.17 | 1.73 h |
| NAT gateway, hours | 0.14 | 3 h |
| Cost Explorer API | 0.08 | 8 requests |
| EBS gp3 | 0.06 | |
| KMS | 0.04 | |
| VPC endpoint, hours | 0.03 | 3 h |
| Public IPv4 | 0.01 | |

Lines under a cent are left out, so the rows come to 6.20 USD. The billed
GPU hours are 1 h 26 min 05 s and 50 min 22 s, against the 1 h 26 min and
50 min 34 s above.

Nothing else in this record was changed.
