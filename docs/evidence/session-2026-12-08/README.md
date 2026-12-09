# Session 4, 2026-12-08: first deploy since the classic loop left, and NetworkPolicy enforcement

A burst session on the project's own account (183590992229, eu-west-1),
deployed through the GitHub Actions OIDC role from `main` at `f454160` and
checked from a laptop with the `mlops` SSO profile. Times are UTC.

**No GPU node ran.** Karpenter's requests for a g5.xlarge spot instance
failed from 13:25 to the teardown: ten `InsufficientCapacityError` events,
each a CreateFleet `UnfulfillableCapacity`. The spot placement score for
g5.xlarge was 1 in all three zones and the account's on-demand G quota is 0.
Everything below ran on the three general nodes, and the one vLLM pod that
was applied stayed Pending throughout. What needs a GPU is listed at the end.

| Run | What | Result |
|---|---|---|
| [48065497569](https://github.com/judeoyovbaire/mlops-platform/actions/runs/48065497569) | deploy, `network_policy` off | green, 23 min from dispatch |
| [48071417381](https://github.com/judeoyovbaire/mlops-platform/actions/runs/48071417381) | deploy, `network_policy` on | failed in stage 1 (finding 1); the add-on update had gone through |
| [48072773435](https://github.com/judeoyovbaire/mlops-platform/actions/runs/48072773435) | the same again | green; the job took 1 min 48 s |

`timeline.txt` has the sequence. `session-terminal-excerpts.txt` holds what
was read from the terminal and not saved at the time; claims below that rest
on it say so. `probes/` has the manifests and scripts that were applied.

## By ticket

| Ticket | Result here | Still open |
|---|---|---|
| JDH-401 part 2, NetworkPolicy | Enforcement on for 38 minutes; the S3-labelled pod is kept from the Hub | The bench Jobs' path to a predictor; a GPU pod under enforcement |
| JDH-401 part 1, weights from S3 | Admission, IRSA, fetch and verify, the wrong-digest case: on a CPU pod, against a test manifest | The real model staged and served; cold start |
| JDH-401 check 8, Kyverno pod rules | Init and ephemeral containers are checked at admission | - |
| JDH-434, Kyverno failures | Breakdown captured; the label values on failing series confirmed | Task 3, what to do about audit findings |
| JDH-431, node sizing (closed) | 64 %, 71 % and 77 % CPU requests; no extra node | - |
| JDH-400, autoscaling | KEDA healthy on Kubernetes 1.37; ScaledObject passes a server dry run | Everything else: needs a GPU |
| JDH-418, observability | Alloy on every node, nothing Pending in `monitoring` | GPU alerts against real series |
| JDH-376, benchmark | - | Needs a GPU |

## What was shown

1. **The platform deploys without RDS, MLflow and Argo Workflows.** Green on
   the first attempt, 23 minutes from dispatch (stage 1 12 min 49 s, stage 2
   6 min 54 s; `timeline.txt`). Three nodes Ready, `platform-baseline` Synced
   and Healthy, no pod outside Running, no Karpenter node before a workload
   (`platform-baseline.txt`). CPU requests on the general nodes: 64 %, 71 %
   and 77 % (`node-requests.txt`).
2. **The publisher allow-list and the pod rules admit the platform, and
   refuse what they should.** Every pod in `mlops` and `kserve` started under
   them. As server-side dry runs (`kyverno-pod-rules-live.txt`): an init
   container off the list, from another publisher on ghcr.io, from ECR, with
   `:latest` or with no tag is denied, and so is a Deployment whose pod
   template has an init container off the list or without limits.
3. **Kyverno checks ephemeral containers at admission.** `kubectl debug` with
   `busybox:1.37` is denied by `restrict-image-registries`, with an untagged
   image by `require-image-tag`, and with `quay.io/nginx/...:1.31.7-alpine`
   it is admitted and runs. Shown for those two rules; `:latest` and a
   privileged ephemeral container were not tried.
4. **The signed images verify at admission.** `llm-bench` (a Job, server dry
   run) and `weights-fetch` (a pod that ran) were both rewritten to their
   digest by `verify-image-signatures`. Two probes that used this repository's
   image with `:latest` and with no tag were refused by the same policy, "no
   signatures found" (`timeline.txt`, 13:33).
5. **With NetworkPolicy enforced, the platform keeps working.** The agent ran
   with `--enable-network-policy=true` from about 13:37 (terminal excerpts).
   After 25 minutes: Argo CD Synced and Healthy, no pod outside Running except
   the vLLM pod waiting for a GPU, no restart after enforcement began, and
   all 34 Prometheus targets up, kubelet, node-exporter, CoreDNS and OpenCost
   among them (`networkpolicy-on-first-look.txt`, `networkpolicy-on-after.txt`).
6. **Control-plane calls into pods arrive with the rules in place.** A
   server dry run of an InferenceService passes KServe's webhooks, which have
   failurePolicy Fail, so that call was made. The KEDA metrics API stays
   Available and answers. The Prometheus operator's and KEDA's admission
   webhooks have failurePolicy Ignore, so a successful apply proves little; a
   PrometheusRule apply took 8.4 s against 6.3 s for a ConfigMap, well under
   the 20 s that two timed-out webhook calls would add
   (`networkpolicy-control-plane.txt`). This does not show that the VPC-range
   rules are what lets the calls in: AWS may exempt them. Removing a rule, or
   policy event logs, would tell.
7. **Enforcement is real.** From an unlabelled pod in `mlops`, DNS answers and
   four destinations time out: `huggingface.co`, S3, the predictor Service and
   Prometheus (`networkpolicy-enforcement-proof.txt`).
8. **A pod with the S3 label is kept from the Hub.** A pod with the
   `vllm-weights` ServiceAccount, the label `mlops.io/weights-source: s3` and
   the signed `weights-fetch` image fetched and verified eight files from the
   bucket under enforcement, with IRSA and no API token mounted. From the
   running pod, one TLS request each: STS (the interface endpoint, a private
   address), S3 and the bucket answer; `huggingface.co`, `cdn-lfs.hf.co`,
   `aws.amazon.com`, `pypi.org` and `stats.vllm.ai` time out
   (`weights-s3-under-enforcement.txt`). A pod labelled `hub` reaches
   `huggingface.co` and not Prometheus.
9. **A wrong pinned digest stops the pod.** `weights-fetch` exits 1 with
   "manifest digest is ..., the pinned digest is ..." and the main container
   never starts.
10. **KEDA 2.21.1 runs on Kubernetes 1.37**, outside its tested range: three
    pods Ready, the external metrics API Available (`keda.txt`), the operator
    scraped (`prometheus-targets.txt`). The operator restarted once during the
    deploy.
11. **The Kyverno failure breakdown (JDH-434).** At 13:30, with the platform
    and one pending vLLM Deployment, all 18 failures were audit-mode rows in
    `mlops` for `require-mlops-labels` and `audit-unsigned-images`
    (`kyverno-failures.txt`). The events on the Deployment named the cause: no
    `app.kubernetes.io/name` label, and the vLLM and nginx images; those
    events were read and not saved. The enforce rows in the 14:08 breakdown
    are this session's own denied probes, which confirms that those label
    values exist on failing series.

## Limits of the above

- The weights test ran on a CPU node against a test manifest of the model's
  eight small files (11.5 MB, staged by hand under `models/session-probe/`),
  not against the 3 GB model. vLLM loaded nothing.
- The test pod had an extra init container that sleeps 30 s, so that its
  policy was attached before `weights-fetch` ran. The agent runs in standard
  mode: a new pod is open until its policies are attached. How long that
  takes was not measured.
- Reachability was tested with one request per host, over IPv4, to the hosts
  named. "Kept from the Hub" means those hosts.
- The bench Jobs' path to a predictor Service under enforcement was not
  tested: no predictor ran.
- From 13:37 to 13:45 enforcement was on while `allow-weights-from-s3` had no
  STS rule, because the first flag-on deploy stopped before stage 2. Nothing
  used that policy then.

## Findings

1. **The deploy role cannot follow an add-on update.** The first deploy with
   `network_policy` ticked failed in stage 1: "waiting for EKS Add-On
   (vpc-cni) update: DescribeUpdate 403" (terminal excerpts). The role has
   `eks:UpdateAddon` and not `eks:DescribeUpdate`; until now add-ons were only
   ever created. The update itself had gone through. The second dispatch was
   green 4 min 23 s later. Fix: add the action to the bootstrap role; an
   in-place cluster or node group update would hit the same gap.
2. **Creating the STS endpoint needed no Route 53 permission.** The deploy
   role created it with private DNS (terminal excerpts).
3. **Two commands in the runbook's new checks are wrong.**
   `kubectl debug --target=...` is refused by Pod Security in `mlops` before
   Kyverno sees it, because the default debug profile adds `SYS_PTRACE`; it
   needs `--profile=restricted`. And a client that follows redirects reports
   STS and S3 as unreachable from the S3 pod: both answer with a redirect to
   `aws.amazon.com`, which the policy blocks.
4. **A bare Pod without limits is admitted in `mlops`.** Most likely the
   LimitRange `mlops-limits` fills in default limits before Kyverno sees the
   pod; that was not confirmed by reading the admitted object. The rule does
   deny a Deployment without them. Likewise a privileged init container was
   refused by Pod Security first, so Kyverno's own rule was not reached.
5. **Alertmanager cannot deliver.** The two receivers post to
   `alertmanager-webhook-logger.monitoring:9095`, and no such Service exists
   (`alertmanager-receiver.txt`; the URL is in
   `infrastructure/helm/aws/prometheus-stack-values.yaml`).
   `AlertmanagerFailedToSendAlerts` and its cluster twin, which is critical,
   were firing at 14:03. The failures began at 13:28, before enforcement.
6. **Staging from a slow uplink fails, and the real model was not staged.**
   `stage_weights.py` downloaded and verified the revision in six minutes,
   then timed out uploading the 3 GB file. It cannot resume: it refuses an
   existing work directory. A retry by hand moved 67 MB in five minutes
   (about 0.2 MB/s) and was stopped and aborted (terminal excerpts). Stage
   from CloudShell or a better link.
7. **This deploy put about 3.8 GB through the NAT gateway** in the ten
   minutes when the nodes joined and the platform was installed, with the S3
   gateway endpoint in place. Afterwards most five-minute sums were 0.1 to
   0.2 MB, with bursts of 26 MB and 78 MB (`nat-gateway-traffic.txt`). So a
   platform deploy accounts for about 4 GB in today's configuration. The
   session of 2026-11-29 ran a different platform without the endpoint, so
   this does not settle its 68 GB; the GPU nodes' pulls remain the likely
   bulk and remain unmeasured.
8. **Prometheus is not reachable through the API server's service proxy.**
   The request timed out with enforcement off; a port-forward worked
   (terminal excerpts). Not investigated.
9. **Twenty alerts were firing at 14:03** (`networkpolicy-on-after.txt`;
   the lines are cut at about 250 characters). Besides the Alertmanager
   pair: `KyvernoPolicyViolations` (audit findings and this session's denied
   probes), the alerts about the vLLM pod that never got a node, and the
   quota and overcommit warnings that fire on the bare platform.

## Not done: needs a GPU

- JDH-400: the ScaledObject applied for real, scale-out and scale-in
  timings, the failure path, the board screenshot.
- JDH-401: the real model staged and served from S3, vLLM v0.32 starting
  from a local directory, cold start against the Hub path, the bench Jobs
  reaching a predictor under enforcement.
- JDH-418: the GPU alerts against real DCGM series.
- JDH-376: the open-loop run and the stalled point.

Runbook "NetworkPolicy checks": 1 to 5 and 7 to 9 were run, 4 and 5 on CPU
pods in place of the vLLM services; 6 (bench Job to predictor) was not; 10
(turn it off) was not needed.

## Teardown

`scripts/destroy-aws.sh --force` with Terraform 1.17.3, from 14:15:49 to
14:34:53: 19 minutes, one pass, exit 0. Terraform destroyed 162 resources
after the script's Kubernetes cleanup, and the script's verification passed.
The sweep is clean (`teardown-sweep.txt`): no instance, NAT gateway, address,
volume, network interface, VPC endpoint, cluster, VPC, secret or log group;
only the state bucket; the dev state holds no resources. The cluster existed
for about 1 h 20 min.

## Cost

**0.84 USD** for the session, out of 0.88 USD billed to the account for
2026-12-08 (Cost Explorer, unblended, read 2026-12-09 11:23 UTC, still marked
estimated). The other 0.04 USD is the KMS key that outlives sessions and one
Cost Explorer request. No GPU instance was launched.

| Item | Usage billed | USD | Share |
|---|---|---|---|
| Three t3.large nodes | 3.65 h | 0.333 | 39 % |
| NAT gateway, data | 3.80 GB | 0.182 | 22 % |
| EKS control plane | 1.31 h | 0.131 | 16 % |
| NAT gateway, hours | 2 h (part hours count whole) | 0.096 | 11 % |
| Data transfer between zones | 5.13 GB | 0.041 | 5 % |
| STS endpoint, three interfaces | 3 h (one part hour each) | 0.033 | 4 % |
| EBS volumes and public addresses | | 0.025 | 3 % |
| S3 requests and storage | | 0.002 | under 1 % |

The NAT gateway is a third of the bill, and the 3.80 GB it carried matches
finding 7: almost all of it passed in the ten minutes of the deploy. The whole
breakdown by usage type is in `cost-by-usage-type.txt`.
