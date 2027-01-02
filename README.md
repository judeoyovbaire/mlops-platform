# GPU Inference Platform on AWS EKS

An LLM inference platform on EKS, being built to measure what serving costs and how it
behaves on spot GPUs: Karpenter-provisioned A10G nodes, vLLM on KServe, GPU and
request telemetry, and a signed, policy-enforced supply chain. Everything runs in
short burst sessions on one AWS account and is torn down the same day.

[![CI/CD](https://github.com/judeoyovbaire/mlops-platform/actions/workflows/ci-cd.yaml/badge.svg)](https://github.com/judeoyovbaire/mlops-platform/actions/workflows/ci-cd.yaml)

## Results

Measured on 2026-11-29 with vLLM v0.32.0, one spot g5.xlarge (NVIDIA A10G 24 GB,
0.72 USD/hour) per model: 512 input tokens, 256 output tokens, 4 concurrent requests.

| Model | Precision | TTFT p50 / p95 | Output tok/s | $ per 1M output tokens |
|---|---|---|---|---|
| Qwen2.5-7B-Instruct | bf16 | 0.55 s / 0.59 s | 114 | 1.76 |
| Qwen2.5-7B-Instruct-AWQ | AWQ 4-bit | 0.54 s / 0.61 s | 310 | 0.65 |
| Qwen2.5-1.5B-Instruct | bf16 | 0.22 s / 0.23 s | 440 | 0.46 |

How to read it: closed-loop load with requests arriving in simultaneous bursts, 24
to 48 requests per point. The price is the GPU node alone with the GPU busy all
hour: a floor, not a serving bill. Output quality was not compared. At higher
concurrency the cost falls further (AWQ: 0.38 USD at 8, the 1.5B model: 0.14 USD at
16, both still with a first token inside 1 s). The full sweep (three prompt lengths,
four concurrency levels), the method and its limits, one point that stalled, and a
cross-check against `vllm bench serve` (within 3%) are in
[`examples/llm-inference/results/`](examples/llm-inference/results/), with a
[one-page summary of the findings](examples/llm-inference/results/FINDINGS.md) and a
chart. The numbers come from `scripts/benchmark/llm_bench.py`.

![Output tokens per second against concurrency for the three models, 512 input and 256 output tokens](examples/llm-inference/results/throughput-512-256.svg)

![Grafana board during the benchmark: vLLM latency and queue depth, GPU utilisation and memory, spot cost](docs/evidence/session-2026-11-29/llm-serving-board.png)

The board during the sweeps, all three models. It shows that the telemetry works;
it is not the source of the table. Its tiles are 5-minute rates over every service,
its cost tile blends prompt and generated tokens, and its latency lines come from
histogram buckets. The image is the dashboard in this repo with the fixes the
session produced, loaded into Grafana by hand and rendered through a public view
([details](docs/evidence/session-2026-11-29/README.md)).

## What is proven today

With 15 minutes, read in this order: the
[one-page findings](examples/llm-inference/results/FINDINGS.md), the
[record of the 2026-12-31 session](docs/evidence/session-2026-12-31/README.md),
and the list of [what has run on a cluster and what has not](docs/architecture.md)
at the top of the architecture document.

- **Benchmark on a spot A10G, 2026-11-29**
  ([session notes](docs/evidence/session-2026-11-29/README.md)): the table
  above, GPU and request telemetry from a live spot node, and a route
  allowlist in front of vLLM checked from another namespace.
- **Autoscaling on inference load, 2026-12-23**
  ([session notes](docs/evidence/session-2026-12-23/README.md)): KEDA scaled
  the 1.5B service from one replica to two and back under load.
- **Weight supply chain, 2026-12-23** (same notes): the same model was served
  from a verified copy in S3 with the Hub unreachable.
- **Signed images, 2026-12-23** (same notes): both signed images were
  verified at admission.
- **Benchmark again and the scale-in drain, 2026-12-31**
  ([session notes](docs/evidence/session-2026-12-31/README.md)): both 7B
  models under a steady arrival rate up to where they stop keeping up, and
  the run across the scale-in without a failed request. In that session the
  cluster also refused the harness image: the policy could not read the
  signature format the build has used since #229. The policy was changed
  the next day and tried in a local cluster only.

Each session has a directory under [`docs/evidence/`](docs/evidence/) with its
captures and a README that says what they show.

## Architecture

```mermaid
graph LR
    CI[GitHub Actions<br/>OIDC, no static keys] -->|terraform apply| TF[Terraform]
    CI -->|build, sign, attest| GHCR[(GHCR images)]
    TF --> EKS[EKS cluster]
    TF --> HELM[Controllers via Helm<br/>Karpenter, KServe, Kyverno,<br/>ArgoCD, Prometheus, KEDA]
    TF -->|applies and waits for health| ARGO[ArgoCD platform-baseline]
    ARGO -->|owns infrastructure/kubernetes| POL[Policies, quotas,<br/>alert rules, dashboards]
    EKS --> KARP[Karpenter GPU pool<br/>g5 / A10G spot]
    KARP --> VLLM[vLLM on KServe]
    GHCR -->|signature verified by Kyverno| PIPE[Benchmark harness<br/>image llm-bench]
    HUB[(vLLM image<br/>docker.io)] -->|registry allow-list,<br/>tag pinned| VLLM
    VLLM -->|/metrics scraped| PROM[Prometheus + Grafana<br/>DCGM exporter]
```

| Layer | What runs | Where it is defined |
|---|---|---|
| Cluster | EKS, VPC, S3, KMS, IRSA roles | `infrastructure/terraform/modules/eks` |
| Platform | Helm releases, namespaces, Karpenter pools, Kyverno policies | `infrastructure/terraform/modules/aws-platform` |
| Baseline | Governance and network policies, quotas, PDBs, alert rules, dashboards | `infrastructure/kubernetes`, synced by ArgoCD |
| Serving | vLLM InferenceServices, benchmark harness | `examples/llm-inference`, `scripts/benchmark` |
| Supply chain | Build, keyless signing, provenance, scanners | `.github/workflows` |

## Security posture

What is enforced:

- In the `mlops` namespace, images under
  `ghcr.io/judeoyovbaire/mlops-platform/*` must carry a keyless Cosign signature
  from this repository's build workflow on `main`
  ([ADR-008](docs/adr/008-supply-chain-security.md)). Builds attach SLSA v1
  Build L2 provenance.
- Third-party images, including vLLM, are limited to an allow-listed set of
  registries. They are not signature-verified.
- CI authenticates to AWS with OIDC; pods use IRSA. There are no static AWS
  credentials.
- No platform UI is exposed through a load balancer; access is by
  `kubectl port-forward`.
- Trivy and Checkov fail CI on new infrastructure findings; `main` requires all
  checks to pass through a pull request.

Known gaps, tracked openly:

- NetworkPolicies are enforced by default only since January 2027
  (`enable_network_policy`, the VPC CNI network policy agent). The platform
  has run with them enforced three times, on 2026-12-08 and, with GPU pods
  serving, on 2026-12-23 and 2026-12-31. The agent runs in standard mode, so
  a new pod is open until its policies are attached.
- The three benchmark services still download their weights from the Hugging
  Face Hub at pod start, pinned to a commit. The verified copy in S3 (staging
  script, a `weights-fetch` image that checks every file against a manifest
  whose digest is pinned in git, a read-only role, and an InferenceService
  that uses them) served the 1.5B model on a GPU on 2026-12-23. For the two
  7B models the two InferenceServices, their pinned digests and a workflow
  that stages from a CI runner are written (2027-01-02) and have not run;
  nothing of theirs has been in a bucket. The bucket is
  destroyed with the cluster, so every session stages again, and there is
  no node-local cache.
- The signed-image path has two subjects, the benchmark harness image
  (`llm-bench`) and `weights-fetch`. Kyverno verified both at admission on
  2026-12-23 (a benchmark Job and the init container of the S3 service).
  Third-party images are still not signature-verified.
- Cost per token in the autoscaling run documents is priced for one
  g5.xlarge while two nodes served: the harness takes one price. The
  [findings](examples/llm-inference/results/FINDINGS.md#4-what-the-second-replica-cost)
  give the figure at what both nodes cost.
- 7 of 4,000 requests failed in the run across the scale-in on 2026-12-23,
  most likely streams open on the removed pod. The predictors now wait 45 s
  before stopping, and on 2026-12-31 the same run finished 4,000 of 4,000.
  One run each way.
- The open-loop figures of 2026-12-31 were taken from a laptop through a
  port-forward with a round trip of about half a second, and three levels
  for the bf16 model are spoiled by stalls on that path. The same sweeps
  from inside the cluster have not run.
- The `GPUXidError` alert has never been seen to fire: its series only exists
  after a GPU error.

## Run a session

Prerequisites: an AWS account you control, AWS CLI, Terraform 1.17, kubectl,
Helm, and a spot quota for G-family instances (see
[`examples/llm-inference`](examples/llm-inference/README.md)).

```bash
# One-time: state bucket and GitHub OIDC role.
# Follow infrastructure/terraform/bootstrap/aws/README.md (fresh accounts differ).

# Each session: build, use, tear down
make deploy-aws                # EKS, controllers, ArgoCD baseline
make port-forward-grafana      # http://localhost:3000
kubectl apply -f examples/llm-inference/kserve-vllm.yaml \
  -l 'mlops.io/bench-config in (shared, bf16, awq)'   # two GPUs; the example README has the steps
make destroy-aws               # same day
```

Infracost estimates the cost of pull requests that change Terraform. Teardown is
covered in [docs/runbooks/teardown.md](docs/runbooks/teardown.md).

## Repository layout

```
infrastructure/terraform   bootstrap/aws, environments/aws/dev, modules/{eks,aws-platform}
infrastructure/kubernetes  the ArgoCD-synced baseline
infrastructure/helm        Helm values for AWS and shared charts
examples/llm-inference     vLLM on KServe: manifests, autoscaling, benchmark results
scripts/                   benchmark harness (a signed image), dashboard generator, deploy and teardown
tests/                     manifest consistency tests, harness tests, Kyverno policy tests
docs/                      ADRs, retro, evidence, runbooks
```

## Roadmap

1. Done 2026-11-29: GPU observability (DCGM on the Karpenter pool, vLLM metrics
   scraped, one Grafana board) and the benchmark results in the table above.
   Evidence: [`docs/evidence/session-2026-11-29/`](docs/evidence/session-2026-11-29/).
2. Done 2026-12-31: an open-loop (steady arrival rate) run next to the burst
   numbers, from a laptop. Evidence:
   [`docs/evidence/session-2026-12-31/`](docs/evidence/session-2026-12-31/).
   Next on the benchmark: the same sweeps from inside the cluster, and
   output quality of AWQ against bf16.
3. Done 2026-12-23: autoscaling on inference load (requests in flight per
   replica), with the scale-out, the scale-in and the failure path on record.
   Evidence: [`docs/evidence/session-2026-12-23/`](docs/evidence/session-2026-12-23/).
   The requests that failed at scale-in did not fail on 2026-12-31, with a
   wait before the pod stops. Open: the cold scale-out, 6 to 8 minutes.
4. Done 2026-12-23: weight supply chain. The 1.5B model was served from a
   copy in S3 that is hashed and pinned, with egress to the Hub blocked by
   NetworkPolicy (same evidence). Enforcement is the default since
   January 2027. Open: the two 7B models. Their S3 services, pins and a
   staging workflow are written and have not run.
5. Inference-aware routing with the Gateway API Inference Extension.
6. Training side: Kueue and a LoRA job with checkpointing.

Decisions and their reasoning are in [docs/adr](docs/adr/README.md).

## History

Before the pivot to LLM inference
([ADR-017](docs/adr/017-pivot-to-llm-inference-on-eks.md)) this repository
held a classic MLOps loop. It was run end to end on EKS in July 2026: a CI
dispatch built the cluster, a training pipeline registered a model, CI deployed
it to KServe through Kyverno admission, and a metric-gated analysis rolled back
a degraded version automatically. That loop is reproducible from tag
`classic-loop-final`, not from `main`.

- [Deployment retrospective](docs/retros/aws-deploy-retro-2026-07.md): 38 defects
  found and fixed through the pipeline, and the green rebuild run.
- [ADR-016](docs/adr/016-rawdeployment-canary-and-observability.md): why the
  rollback is post-deploy verification, not traffic splitting, under KServe
  RawDeployment.
- [Rollback evidence](docs/evidence/): the AnalysisRun and the error-rate timeline
  from the live demonstration.

The whole classic loop (sklearn pipeline, MLflow registry and its database,
MLServer, Argo Workflows, Events and Rollouts) left `main` on 2026-11-29
([ADR-017, addendum](docs/adr/017-pivot-to-llm-inference-on-eks.md)) and is
preserved at tag
[`classic-loop-final`](https://github.com/judeoyovbaire/mlops-platform/tree/classic-loop-final).
The earlier multi-cloud version is preserved at tag
[`v1-classic-mlops`](https://github.com/judeoyovbaire/mlops-platform/tree/v1-classic-mlops).

## License

MIT. Author: Jude Oyovbaire.
