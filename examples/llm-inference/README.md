# LLM Inference with vLLM on KServe (JDH-376)

Real vLLM serving on real GPUs, with an honest benchmark. The previous
version of this example had never been launched - it forced FLASH_ATTN on
hardware that aborts on it, carried Knative annotations under
RawDeployment, and its nodeSelector matched no node the platform creates.
This version is built for the platform's actual GPU strategy (JDH-375).

## What deploys

`kserve-vllm.yaml` - three configurations from one ungated Apache-2.0 model
family, one g5.xlarge (NVIDIA A10G 24GB, spot) each:

| InferenceService | Model | Precision | Why |
|---|---|---|---|
| `llm-qwen-bf16` | Qwen/Qwen2.5-7B-Instruct | bfloat16 | baseline |
| `llm-qwen-awq` | Qwen/Qwen2.5-7B-Instruct-AWQ | AWQ 4-bit | the production default |
| `llm-qwen-1p5b` | Qwen/Qwen2.5-1.5B-Instruct | bfloat16 | what a smaller model buys on the same GPU |

All three pin their HuggingFace revision to a commit SHA (immutable refs for
models - the same principle the platform enforces for image tags). The GPU
pool allows two nodes at once, so a session applies the shared ConfigMap and
two models by label (`mlops.io/bench-config`: `shared`, `bf16`, `awq`,
`1p5b`); a third pod would stay Pending until a node frees up.

`kserve-vllm-s3.yaml` holds a copy of each, with `-s3` on its name, loading
weights that were staged in S3 and verified before start
([below](#serving-from-staged-weights)). `llm-qwen-1p5b-s3` ran on
2026-12-23. `llm-qwen-bf16-s3` and `llm-qwen-awq-s3` are written and have
not run.

Each pod runs vLLM on `127.0.0.1:8000` behind an nginx sidecar on `:8080`.
The sidecar forwards `/v1/` (vLLM checks the API key there), `GET /health`
and `GET /metrics`, and answers 404 for everything else. vLLM serves
`/invocations`, `/pause`, `/abort_requests`, `/tokenize` and other routes
without a token (its `docs/usage/security.md` says not to rely on `--api-key`
alone); the sidecar does not forward them. This is a route allowlist, not a
second authentication layer: `/health` and `/metrics` stay open by design,
`/v1` is protected by vLLM's own key check, and anyone who can
`kubectl exec` or port-forward into the pod still reaches vLLM on loopback.
It was tested with podman against a stand-in upstream and checked on the
cluster on 2026-11-29 from another namespace
([capture](../../docs/evidence/session-2026-11-29/route-allowlist-checks.txt);
[ADR-020](../../docs/adr/020-route-allowlist-in-front-of-vllm.md)). Benchmark
numbers include the proxy hop, which is what a client of this endpoint sees.

Why A10G and not L4: **eu-west-1 offers no g6/L4 instances** (verified via
AWS spot advisor data). The A10G matches the L4's 24GB with ~2x the memory
bandwidth and full FlashAttention-2 support - benchmarks stay representative.

## Prerequisites

1. **Spot-G quota**: `All G and VT Spot Instance Requests` >= 4 vCPUs
   (8 to run two configs concurrently). Fresh accounts have 0 - request
   an increase and wait for approval before any session.
2. **nvidia-device-plugin**: installed by the platform
   (`aws-platform/gpu.tf`) - without it, GPU nodes boot with drivers but
   Kubernetes never sees `nvidia.com/gpu`.
3. The Karpenter GPU pool (spot-only, g5 only, 4h node expiry) ships with
   the platform.

## Run a benchmark session

```bash
# The OpenAI routes (/v1/*) require a Bearer token (vLLM --api-key via
# VLLM_API_KEY). Without the Secret the pods sit in CreateContainerConfigError.
export VLLM_API_KEY=$(openssl rand -hex 24)
kubectl create secret generic vllm-api-key -n mlops \
  --from-literal=api-key="$VLLM_API_KEY" --dry-run=client -o yaml | kubectl apply -f -
# In a new shell, recover the key instead of generating a new one:
#   export VLLM_API_KEY=$(kubectl get secret vllm-api-key -n mlops -o jsonpath='{.data.api-key}' | base64 -d)

# The ConfigMap plus two of the three models (the GPU pool allows two nodes).
kubectl apply -f kserve-vllm.yaml -l 'mlops.io/bench-config in (shared, bf16, awq)'
kubectl wait --for=condition=Ready inferenceservice/llm-qwen-bf16 -n mlops --timeout=900s
# node ~2 min (spot), image pull + model download + load ~5-8 min

SVC=$(kubectl get svc -n mlops -l serving.kserve.io/inferenceservice=llm-qwen-bf16 -o jsonpath='{.items[0].metadata.name}')
kubectl port-forward -n mlops svc/$SVC 8080:80 &

# llm_bench.py reads the token from $VLLM_API_KEY (or pass --api-key)
python ../../scripts/benchmark/llm_bench.py \
  --base-url http://localhost:8080 --model qwen25-7b \
  --concurrency 1,4,8,16 --requests-per-level 24 \
  --shapes 128:128,512:256,2048:256 \
  --gpu-hourly-usd 0.77 --date $(date -u +%F) \
  --output-json results/bf16.json --output-md results/bf16.md
# repeat against llm-qwen-awq (--model qwen25-7b-awq) and
# llm-qwen-1p5b (--model qwen25-1.5b)
```

Set `--gpu-hourly-usd` to the node's actual spot price (the "g5 spot price by
zone" panel on the Grafana board, or the EC2 console); 0.77 is the July
figure.

The harness measures TTFT and TPOT p50/p95, end-to-end latency, per-request
decode speed, aggregate throughput (the continuous-batching payoff) and
goodput (requests per second inside `--slo-ttft-ms` / `--slo-tpot-ms`). It
derives **$/Mtok** from the spot rate twice: per million output tokens (the
headline) and blended over input plus output tokens. Both assume the GPU is
busy at that concurrency all hour. Results are committed under `results/`;
`results/README.md` describes the method and its limits.

`--shapes` sweeps input:output lengths in tokens. For each shape the harness
sizes a synthetic prompt against the endpoint's own `usage.prompt_tokens`,
starts every prompt with a random tag, and sends vLLM's `ignore_eos` so every
reply runs to the full output length. vLLM's prefix cache (on by default) can
then only reuse the chat-template preamble in front of the user text; the
report's "cache hit" column is the share of prompt tokens it actually served,
read from vLLM's own counters. Without `--shapes` the eight fixed prompts
cycle and TTFT after the first pass includes cache hits.

Every level sends whole rounds of its concurrency, at least three, so
`--requests-per-level 24` becomes 48 requests at concurrency 16. A request
counts as failed if the stream carries an error, ends without a usage block,
or (with `ignore_eos`) is not exactly the output length.

### Open loop: a steady arrival rate

The sweep above is closed loop: the latencies are those of bursts of N
requests. `--arrival-rate` sends requests at Poisson arrival times at a set
rate instead, whether or not earlier ones have returned, which is how
independent users arrive. It ran against both 7B models on 2026-12-31, from
a laptop through a port-forward
([results](results/README.md#second-session-2026-12-31)).

```bash
python ../../scripts/benchmark/llm_bench.py \
  --base-url http://localhost:8080 --model qwen25-7b-awq \
  --arrival-rate 2,4,8,12 --duration-s 120 --shapes 512:256 \
  --gpu-hourly-usd 0.77 --date $(date -u +%F) \
  --output-json results/awq-open.json --output-md results/awq-open.md
```

Each level is one rate for `--duration-s` of arrivals, then the wait for the
replies. Reading the report:

- **Latencies** cover every request that succeeded, including those that
  returned after arrivals stopped.
- **tok/s, req/s, goodput and $/Mtok** count the requests that returned
  inside the arrival window, over the window. Below saturation that is a
  little under the offered load, because the window opens with no reply yet.
  Past it, it is what the service delivered. The price is for that level's
  throughput, not for a GPU kept busy.
- **"sent req/s"** is what went out. A Poisson count is random, so it differs
  from the rate; `--seed` and the rate fix the schedule, and every shape gets
  the same schedule for a rate.
- **"in flight end"** is the number of requests open when arrivals stopped.
  A service that keeps up holds about the rate times the end-to-end latency
  (8 requests per second at 2 s each is about 16). Far more than that means
  it was falling behind for the whole level: its TTFT is a queue that was
  still growing, and a longer run would show a worse number.
- **"not sent"** counts arrivals that found `--max-in-flight` (256) requests
  already open. If it is not zero the level is not a measurement of the
  service: the latencies are those of the requests that got in.
- The JSON also has `dispatch_lag_p95_ms` and `dispatch_lag_max_ms`, how late
  the harness itself was in sending. If they are not small next to TTFT, the
  client was the bottleneck.

Pick rates around the closed-loop throughput: a level at concurrency N that
gave R requests per second says where saturation is likely to be.

`bench-job.yaml` has the sweep as a Job for each 7B model, from the signed
image, so that neither the laptop nor a port-forward is in the path. Neither
has run on a cluster: on 2026-12-31 admission refused the image, because
the signature policy did not read the format the build now signs in
([session record](../../docs/evidence/session-2026-12-31/README.md), finding
1). The policy has been changed since and the image passes it in a local
cluster; the Jobs are the first thing to run in the next session:

```bash
# llm-qwen-bf16 Ready, one replica, nothing else calling it.
kubectl apply -f bench-job.yaml -l mlops.io/bench-run=open-bf16
kubectl logs -n mlops -f --timestamps job/llm-bench-open-bf16
kubectl logs -n mlops job/llm-bench-open-bf16 \
  | sed -n '/^--- run.json ---$/,$p' | tail -n +2 > results/bf16-open.json
# The same for the AWQ model: open-awq, results/awq-open.json.
```

Each sends at eight rates for three minutes of arrivals, at 512:256 only,
about 25 to 30 minutes in all. The rates start under what the model did
inside the latency target on 2026-11-29 and end at more than twice what it
did at 16 clients ([results/](results/README.md)): 0.25 to 4 requests per
second for BF16, 0.5 to 8 for AWQ. Run from the laptop on 2026-12-31, those
rates went past saturation for both models: AWQ replied at about 4.3
requests per second and BF16 at about 2.3. If a last level still keeps
up, the sweep has not reached it: delete the Job, raise `ARRIVAL_RATES` and
run it again. Set
`GPU_HOURLY_USD` to the day's spot price first, as for the autoscaling runs.

### Cross-check one point against vLLM's own benchmark

The harness is hand-written, so one point per session is checked against
`vllm bench serve` from the serving image (it runs there without its optional
benchmark extras; first run 2026-11-29). It runs inside the predictor container, so
it shares that container's CPU and memory limits with the server, talks to
vLLM directly on loopback (no sidecar, no port-forward), and downloads the
tokenizer from the Hub. Treat it as a sanity check on the order of magnitude,
not as a second result:

```bash
POD=$(kubectl get pod -n mlops -l serving.kserve.io/inferenceservice=llm-qwen-bf16 -o name | head -1)
# The key is read from the pod's own environment, not from this shell.
kubectl exec -n mlops "$POD" -c kserve-container -- sh -c \
  'OPENAI_API_KEY="$VLLM_API_KEY" vllm bench serve --backend openai-chat \
   --base-url http://127.0.0.1:8000 --endpoint /v1/chat/completions \
   --model Qwen/Qwen2.5-7B-Instruct --served-model-name qwen25-7b \
   --dataset-name random --random-input-len 512 --random-output-len 256 \
   --ignore-eos --temperature 0 --num-prompts 24 --max-concurrency 8'
```

Compare its median TTFT, median TPOT and output token throughput with the
harness row for 512:256 at concurrency 8, and record both in the results.
Expected differences: its 512 input tokens exclude the chat template (the
harness's include it), its TTFT stops at the first chunk rather than the
first non-empty one, and it has no proxy or port-forward in the path.

## Metrics

vLLM serves Prometheus metrics at `/metrics`, outside the API key; the sidecar
forwards `GET /metrics` on port 8080. The `vllm-inference` ScrapeConfig
(`infrastructure/kubernetes/monitoring.yaml`) scrapes every predictor pod
labelled `mlops.io/serving-runtime: vllm`, and the DCGM exporter runs on the
GPU node. The Grafana board "LLM Serving on GPU" (MLOps folder) puts time to
first token, inter-token latency, queue depth and KV-cache use next to GPU
utilisation, GPU memory and the node's spot price. Keep it open during a
benchmark run: queue depth and KV-cache use explain the latency numbers the
harness reports. Do not pass `--disable-log-stats`; it removes the `vllm:`
series.

## Autoscaling

`autoscaling.yaml` scales `llm-qwen-1p5b` from one replica to two with KEDA
(installed by the platform, `aws-platform/autoscaling.tf`). It is
checked against the manifests in unit tests and against the chart with
`helm template`, and it ran on a cluster on 2026-12-23 with KEDA 2.21.2
([evidence](../../docs/evidence/session-2026-12-23/README.md)). The results
are at the end of this section.

The signal is requests in flight (`vllm:num_requests_running` plus
`vllm:num_requests_waiting`) per replica, with a target of 24, three quarters
of `--max-num-seqs`. Queue depth alone would not hold a decision: the queue
empties when the second replica takes traffic, the replica is removed, and
the queue returns. KServe's own `keda` autoscaler class was not used because
at v0.21 it has no fallback, no scale-down policy and no way to treat an
empty query result as an error; the InferenceService is marked
`serving.kserve.io/autoscalerClass: external` and the ScaledObject is written
by hand.

```bash
# The 1.5B model alone: its second replica takes the pool's second node.
kubectl apply -f kserve-vllm.yaml -l 'mlops.io/bench-config in (shared, 1p5b)'
kubectl wait --for=condition=Ready inferenceservice/llm-qwen-1p5b -n mlops --timeout=900s
kubectl apply -f autoscaling.yaml
kubectl get scaledobject,hpa -n mlops   # READY True; keda-hpa-llm-qwen-1p5b, min 1, max 2
```

**The load has to come from inside the cluster.** `kubectl port-forward`,
to a pod or to the Service, pins to one pod: all the clients would stay on
the first replica and the second would start and serve nothing. Through the
ClusterIP the harness is balanced, because it opens a new connection for
every request. `bench-job.yaml` runs the harness as a Job from the signed
`llm-bench` image, four runs picked by label and run one at a time (the
file also holds two open-loop sweeps, under "Open loop" above, so never
apply it without `-l`):

```bash
# 1. 16 clients, under the target, about 5 minutes: stays at one replica.
kubectl apply -f bench-job.yaml -l mlops.io/bench-run=below-target
kubectl logs -n mlops -f --timestamps job/llm-bench-below-target
# 2. 48 clients, across the scale-out: 32 run and 16 wait on the first
#    replica until the second serves.
kubectl apply -f bench-job.yaml -l mlops.io/bench-run=scale-out
# 3. The same 48 clients once both replicas are Ready.
kubectl apply -f bench-job.yaml -l mlops.io/bench-run=two-replicas
# 4. 16 clients, straight after run 3: the second replica is removed about
#    five minutes in, while requests are in flight.
kubectl apply -f bench-job.yaml -l mlops.io/bench-run=scale-in

# The run document, from the Job's log, into results/:
kubectl logs -n mlops job/llm-bench-two-replicas \
  | sed -n '/^--- run.json ---$/,$p' | tail -n +2 > results/autoscaling-two-replicas.json
```

`kubectl logs -f` fails for a few seconds while the container is being
created; run it again. With `--timestamps`, the harness's first line for the
level is the time the load started.

Kyverno verifies the image's signature when the Job is created, so a
verification failure is an error from `kubectl apply`, and it is a finding
about the supply chain, not about the benchmark. After a successful apply
the Job's pod template carries the image by digest:

```bash
kubectl get job -n mlops llm-bench-below-target \
  -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
```

The request counts (1,760, 12,000, 4,512 and 4,000) were sized from 5.7
requests per second at 512:256 and 16 clients on 2026-11-29, and from
guesses for 48 clients: about 10 per second on one replica and 15 on two.
On 2026-12-23 two replicas gave 14.9. A closed-loop level has no duration
option, so check the wall clock rather than trust the counts. Run 2 reports one set of numbers for a period that starts on one
replica and ends on two; the board's latency panels show the two phases
apart. With two replicas the "cache hit" column is not meaningful: the
harness reads the counters before and after from whichever replica the
Service picks.

What happened on 2026-12-23, 512:256, one 1.5B replica per GPU node:

| Run | Clients | Replicas | ok / failed | TTFT p50 | TTFT p95 | req/s |
|---|---|---|---|---|---|---|
| 1, below target | 16 | 1 | 1760 / 0 | 0.246 s | 0.370 s | 5.9 |
| 2, across the scale-out | 48 | 1 then 2 | 12000 / 0 | 0.089 s | 3.208 s | 12.7 |
| 3, two replicas | 48 | 2 | 4512 / 0 | 0.076 s | 0.169 s | 14.9 |
| 4, across the scale-in | 16 | 2 then 1 | 3993 / 7 | 0.058 s | 0.222 s | 6.1 |

![Requests in flight against the target, and replicas counted by the HPA and Ready, over the four runs](results/autoscaling-timeline.svg)

The timeline is drawn from the session's captures
(`scripts/benchmark/autoscaling_chart.py`); what the second replica cost is
in [the findings](results/FINDINGS.md#4-what-the-second-replica-cost).

- Scale-out: the decision came 8 seconds after the load started, the new
  node was Ready 48 seconds later, and the second replica served 6 min 18 s
  after the decision. Requests waited on the first replica until then: over
  run 2 as a whole 85 % met a 1 s TTFT target.
- Scale-in came five minutes after the load dropped. 7 of 4,000 requests
  failed in run 4 ("stream ended without a usage block"), which fits streams
  open on the removed pod but is not tied to it by a capture; the pod had
  the default 30 seconds to stop and got SIGTERM at once.
- With the trigger pointed at a dead port under load, the ScaledObject went
  to its fallback and the replica count stayed at two.

- The run documents are `results/autoscaling-*.json`. Their cost per token
  is priced for one g5.xlarge in every run, while two nodes served in runs 2
  to 4 and the second was a g5.2xlarge: run 3's 0.048 USD per million output
  tokens is about 0.117 at what the two nodes cost.

Since then the predictors drain before they stop. A deleted pod is taken out
of the Service's endpoints, which takes a moment to reach every node, and
both containers wait 45 s in `preStop` before their stop signal, so late
arrivals are still served and a stream that is already open can finish
through the sidecar; the pod has 75 s in all. 45 s is about twice the slowest
p95 in [results/](results/README.md) (20.3 s). The price is that a removed
replica's GPU node stays about 45 s longer, and so does a rollout.

The four runs again on 2026-12-31, with the drain
([evidence](../../docs/evidence/session-2026-12-31/README.md), documents in
`results/2026-12-31/`), both nodes g5.xlarge:

| Run | Clients | Replicas | ok / failed | TTFT p50 | TTFT p95 | req/s |
|---|---|---|---|---|---|---|
| 1, below target | 16 | 1 | 1760 / 0 | 0.246 s | 0.368 s | 5.9 |
| 2, across the scale-out | 48 | 1 then 2 | 12000 / 0 | 0.102 s | 3.204 s | 12.2 |
| 3, two replicas | 48 | 2 | 4512 / 0 | 0.073 s | 0.220 s | 15.0 |
| 4, across the scale-in | 16 | 2 then 1 | 4000 / 0 | 0.058 s | 0.102 s | 6.3 |

- Scale-in: no request failed in run 4, against 7 on 2026-12-23. The removed
  pod stayed Terminating with both containers running for 46 seconds. One
  run each way: it fits the drain, and does not prove seven would have
  failed again without it.
- Scale-out: the decision came about 5 seconds after the load started and
  the node registered 26 seconds after the pod was created, but the second
  replica was Ready 8 min 03 s after the decision, where it served after
  6 min 18 s on 2026-12-23.
  Why it was slower was not looked into.
- The Jobs ran from the image at `bd714ef`, as on 2026-12-23, not the one
  the file pins: see the note on the open-loop Jobs above.
- The failure path was not repeated. The timeline above is still that of
  2026-12-23.

## Serving from staged weights

`kserve-vllm-s3.yaml` holds three services, each one of the services above
with one change: the weights come from the platform's S3 bucket and are
verified before vLLM starts, and vLLM never asks the Hub for anything.

| InferenceService | Copy of | Staged as | Size | Status |
|---|---|---|---|---|
| `llm-qwen-1p5b-s3` | `llm-qwen-1p5b` | `models/qwen25-1.5b/<revision>` | 3.10 GB | ran on 2026-12-23 |
| `llm-qwen-bf16-s3` | `llm-qwen-bf16` | `models/qwen25-7b/<revision>` | 15.24 GB | written, not run |
| `llm-qwen-awq-s3` | `llm-qwen-awq` | `models/qwen25-7b-awq/<revision>` | 5.58 GB | written, not run |

The 1.5B one ran on a GPU on 2026-12-23
([evidence](../../docs/evidence/session-2026-12-23/README.md)): the init
container verified nine files (3.1 GB) in 40 seconds, vLLM served the model
offline, and the wrong-digest case below stopped the pod. On a cold node
fetch plus load took 2 min 38 s, against 2 min 08 s on the Hub path.

The two 7B ones were added on 2027-01-02 to take the 7B weights off the NAT
gateway ([findings, section 6](results/FINDINGS.md#6-what-a-session-costs-beyond-the-gpu)).
Their digests were computed from the Hub that day; their sizes are the
Hub's for the pinned revisions, read the same day and not saved. Neither
has been staged or served, so nothing below about them is a result. See
[the two 7B models from S3](#the-two-7b-models-from-s3).

How the check works:

- `scripts/weights/stage_weights.py` copies one pinned Hub commit to
  `models/<name>/<revision>/` with a `manifest.json` that lists the size and
  SHA-256 of every file. It refuses a file that differs from what the Hub
  publishes for that commit.
- The manifest's own SHA-256 is written in `kserve-vllm-s3.yaml`. That digest
  in git is what the pod trusts, not the bucket: someone who can write the
  bucket can replace a file and the manifest, and still cannot make the pod
  start.
- The init container (`weights-fetch`, this repository's signed image)
  compares the manifest with the pinned digest, downloads only the files it
  lists, hashes each, and on any difference exits non-zero with the
  directory emptied.

The manifest has a fixed order and no timestamp, so the same commit always
gives the same digest. Anyone can recompute it without AWS access and
without downloading the weights:

```bash
# from the repository root
uv run --with huggingface_hub python scripts/weights/stage_weights.py --manifest-only \
  --repo Qwen/Qwen2.5-1.5B-Instruct \
  --revision 989aa7980e4cf806f80c7fef2b1adb7bc71aa306 --name qwen25-1.5b
```

The 1.5B digest in the file was computed this way on 2026-12-07, and the two
7B digests on 2027-01-02 (the same command with each model's `--repo`,
`--revision` and `--name`). A manifest in the bucket that does not match
makes the pod fail closed.

Staging can also run from a GitHub-hosted runner
(`.github/workflows/stage-weights.yaml`,
[ADR-022](../../docs/adr/022-stage-weights-from-a-ci-runner.md)): its
`verify-pins` action recomputes each digest the same way and needs no AWS
access, and `stage` uploads one large file at a time and refuses a revision
whose digest is not the pin. It stages all three models, one job each. It
has not run against a bucket yet; step 1 below is the laptop path for one
model, which has.

In a session (cluster up, Secret `vllm-api-key` and the shared ConfigMap
applied as above), from `examples/llm-inference`. The file holds three
services and the GPU pool allows two GPUs, so every apply of it takes `-l`:

```bash
# 1. Stage the revision (about 3.1 GB; needs the Hub and the mlops AWS profile).
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
: "${ACCOUNT_ID:?no account id - sign in again (aws sso login --profile mlops)}"
BUCKET="mlops-platform-dev-model-weights-$ACCOUNT_ID"
uv run --with huggingface_hub --with boto3 python ../../scripts/weights/stage_weights.py \
  --repo Qwen/Qwen2.5-1.5B-Instruct \
  --revision 989aa7980e4cf806f80c7fef2b1adb7bc71aa306 --name qwen25-1.5b --bucket "$BUCKET" \
  --workdir "${TMPDIR:-/tmp}/weights-staging"
# If it stops part-way (a slow uplink timed out on 2026-12-08), run the same
# command again with --resume added. That keeps what was downloaded and skips
# what is already in the bucket; the file that was being uploaded starts again
# from its first byte, so on a slow link add --upload-concurrency 1 or stage
# from CloudShell. Without --resume an existing work directory is refused.
# prints "manifest sha256: <digest>". It must equal the digest in
# kserve-vllm-s3.yaml (annotation and --manifest-sha256). If it differs,
# stop: the Hub revision or the manifest format has changed.

# 2. Apply the 1.5B service, with the account id filled in.
sed "s/ACCOUNT_ID/$ACCOUNT_ID/" kserve-vllm-s3.yaml \
  | kubectl apply -f - -l mlops.io/bench-config=1p5b-s3
# The apply creates only the InferenceService. If Kyverno refuses the
# weights-fetch signature, it refuses the Deployment KServe makes from it:
# the apply succeeds and no pod appears. Look here:
#   kubectl describe inferenceservice llm-qwen-1p5b-s3 -n mlops
#   kubectl get events -n mlops --sort-by=.lastTimestamp | tail
kubectl wait --for=condition=Ready inferenceservice/llm-qwen-1p5b-s3 -n mlops --timeout=900s

# 3. Evidence.
POD=$(kubectl get pod -n mlops -l serving.kserve.io/inferenceservice=llm-qwen-1p5b-s3 -o name | head -1)
kubectl logs -n mlops "$POD" -c weights-fetch     # "verified <file>" per file, then the total and the seconds
kubectl get "$POD" -n mlops -o jsonpath='{.spec.initContainers[0].image}'   # rewritten to a digest by Kyverno
kubectl get "$POD" -n mlops -o jsonpath='{range .status.conditions[*]}{.type}={.lastTransitionTime}{"\n"}{end}'
kubectl get "$POD" -n mlops -o jsonpath='{range .status.initContainerStatuses[*]}{.name} {.state.terminated.startedAt} {.state.terminated.finishedAt}{"\n"}{end}{range .status.containerStatuses[*]}{.name} {.state.running.startedAt}{"\n"}{end}'
# Fetch and verify is the init container's startedAt to finishedAt. vLLM's
# load is kserve-container's startedAt to the pod's Ready time. The pod
# conditions alone mislead on a cold node: they include both image pulls.
# Compare with llm-qwen-1p5b (Hub path) in results/README.md, "Cold start",
# which was measured on a warm node.
```

The negative case, which is the point of the exercise:

```bash
# Wrong digest: the init container must fail and vLLM must never start.
# The sed changes the init container's argument only; the annotation keeps
# the real digest.
OLD=$POD
sed -e "s/ACCOUNT_ID/$ACCOUNT_ID/" -e 's/manifest-sha256=[0-9a-f]\{64\}/manifest-sha256='"$(printf '1%.0s' $(seq 64))"'/' \
  kserve-vllm-s3.yaml | kubectl apply -f - -l mlops.io/bench-config=1p5b-s3
kubectl get pods -n mlops -l serving.kserve.io/inferenceservice=llm-qwen-1p5b-s3   # Init:Error, then Init:CrashLoopBackOff
kubectl wait --for=delete "$OLD" -n mlops --timeout=120s    # Recreate: the old pod goes first
POD=$(kubectl get pod -n mlops -l serving.kserve.io/inferenceservice=llm-qwen-1p5b-s3 -o name | head -1)
kubectl logs -n mlops "$POD" -c weights-fetch   # "weights verification failed: manifest digest is ..., the pinned digest is ..."
```

Benchmark it like the Hub-path service (same served model name,
`qwen25-1.5b`): point `BASE_URL` at `llm-qwen-1p5b-s3-predictor`. It takes
one of the two GPU slots.

### The two 7B models from S3

Written on 2027-01-02 and not run: no bucket has held these two revisions,
and neither service has started. The steps are the 1.5B ones with other
names.

```bash
# 1. Stage all three models from a runner, when stage 1 of the deploy is
#    green (the bucket exists from then on). One job per model.
gh workflow run stage-weights.yaml --ref main -f environment=dev -f action=stage
# It returns at once. Wait for all three stage jobs to be green before
# step 2: the manifest is uploaded last, so a pod that starts earlier finds
# none, its init container fails (closed), and it backs off for up to five
# minutes a time on a GPU node that is already billing. What the init
# container logs in that case has not been seen; with the role's list
# permission limited to a prefix it may read as access denied, not as a
# missing object.
gh run watch "$(gh run list --workflow=stage-weights.yaml -L1 --json databaseId --jq '.[0].databaseId')"
# The laptop path in step 1 above still works for one model at a time, with
# that model's --repo, --revision and --name; at the one rate measured there
# the 7B pair would take about two hours to upload (ADR-022, by arithmetic).

# 2. The shared ConfigMap, then the two 7B services from S3 and nothing
#    else from that file.
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
: "${ACCOUNT_ID:?no account id - sign in again (aws sso login --profile mlops)}"
kubectl apply -f kserve-vllm.yaml -l mlops.io/bench-config=shared
sed "s/ACCOUNT_ID/$ACCOUNT_ID/" kserve-vllm-s3.yaml \
  | kubectl apply -f - -l 'mlops.io/bench-config in (bf16-s3, awq-s3)'
kubectl wait --for=condition=Ready inferenceservice/llm-qwen-bf16-s3 \
  inferenceservice/llm-qwen-awq-s3 -n mlops --timeout=900s
```

Do not apply `llm-qwen-bf16` or `llm-qwen-awq` beside them. The GPU pool's
limit is two GPUs (`nvidia.com/gpu: "2"` on the NodePool,
`modules/aws-platform/karpenter.tf`), so a third and fourth pod would stay
Pending, and the Hub-path pods would put the weights back on the NAT
gateway. A session runs one pair or the other: delete one before applying
the other.

How long the init container takes is an estimate. On 2026-12-23 it fetched
and hashed 3.10 GB in 39.9 s
([capture](../../docs/evidence/session-2026-12-23/weights-gpu-pod.txt)). At
the same rate 15.24 GB is about 3 min 16 s and 5.58 GB about 1 min 12 s.
That is arithmetic from one run of a smaller model, not a measurement; a
fetch of the same model on a CPU pod on 2026-12-22 took 48.2 s
([record](../../docs/evidence/session-2026-12-22/README.md)), and at that
rate bf16 is about 3 min 57 s. The vLLM image is pulled only after the init
container ends, so on a new node the fetch and the pull (4 min 46 s and 4 min 48 s
for the two pods of 2026-12-31) come one after the other. Expect `ProgressDeadlineExceeded` on
the InferenceService while a healthy bf16 pod is still starting: KServe
v0.21 gives the Deployment 600 seconds (read from its source), and the
Hub-path bf16 pod already took 10 min 48 s to Ready on 2026-12-31 and
became Ready all the same
([capture](../../docs/evidence/session-2026-12-31/predictors-ready.txt)).
The startup probe's 15 minutes begin when the init container has finished. The
`kubectl wait` above gives node start, both image pulls, the fetch and the
load 15 minutes in all; whether that is enough for the bf16 model has not
been run.

To benchmark them, the closed-loop sweep needs only the other Service in
the port-forward (`llm-qwen-bf16-s3` in the `-l` that finds `SVC`); the
model names are the same, `qwen25-7b` and `qwen25-7b-awq`. The open-loop
Jobs in `bench-job.yaml` name the Hub-path Services. In a local copy,
change one line in each of the two Jobs and leave `MODEL` as it is:

| Job | `BASE_URL`, as committed | For the S3 service |
|---|---|---|
| `llm-bench-open-bf16` | `http://llm-qwen-bf16-predictor.mlops.svc.cluster.local` | `http://llm-qwen-bf16-s3-predictor.mlops.svc.cluster.local` |
| `llm-bench-open-awq` | `http://llm-qwen-awq-predictor.mlops.svc.cluster.local` | `http://llm-qwen-awq-s3-predictor.mlops.svc.cluster.local` |

`allow-bench-egress` already lists both new Services. Save the results
under names that say which path served them, and record the evidence the
runbook lists ("JDH-376, benchmark version 2", step 1) before claiming the
path works.

Traffic to the Hub is refused twice: by the client library's offline
switches, and, once NetworkPolicy is enforced, by the network. The pod's label
`mlops.io/weights-source: s3` selects a policy that allows S3 and STS only
(`allow-weights-from-s3`, Terraform). Enforcement is on by default since
January 2027 (runbook, "NetworkPolicy checks"). With it on, on 2026-12-23, this
pod got "Network is unreachable" for `huggingface.co` and reached S3 and
STS.

## The vLLM image from the session repository

Written on 2027-01-02 and not run: no image has been copied to ECR and no
pod has started from it
([ADR-023](../../docs/adr/023-session-ecr-copy-of-the-vllm-image.md)).

A deploy dispatched with `-f session_image=true` creates a private ECR
repository for the session and copies the vLLM image into it by digest
(`scripts/copy-session-image.sh`). A new GPU node should then get the
image's layers through the VPC's S3 endpoint and not through the NAT
gateway, which bills each GiB; that follows from the route table and has
not been measured.

The manifests here are unchanged. They keep `image: vllm/vllm-openai:<tag>`
for two reasons: Renovate tracks the Docker Hub reference, and the copy
script reads its tag from these lines; and Docker Hub stays the fallback
when the repository is off or the copy failed. The reference is rewritten
with `sed` when the services are applied. The commands, what to check
first and what a session must keep to say it worked are in the
[runbook](../../docs/runbooks/burst-session.md), "JDH-376, benchmark
version 2", step 1.

vLLM's image is not signature-verified, from Docker Hub or from ECR:
`verify-image-signatures` covers this repository's own images only. The
integrity claim for the copy is that its digest in ECR equals the
`linux/amd64` digest on Docker Hub, which the copy step prints.

## Session economics

- g5.xlarge spot: 0.72 USD/hour on 2026-11-29 (0.719 to 0.726 across the three
  zones); ~$0.77/hr on 2026-07-14
- The three sweeps on 2026-11-29 took 19 minutes of wall clock on two nodes
  (33 minutes of GPU node time each, including model loading)
- GPU cost of that session: about 1.1 node-hours, under 1 USD, next to the
  cluster baseline for the whole session
- Karpenter expires GPU nodes after 4h; an AWS Budget configured manually
  in the account (not managed by this repo) alarms at 50%/100% of the
  monthly cap

## Cleanup

```bash
kubectl delete -f bench-job.yaml --ignore-not-found
kubectl delete -f autoscaling.yaml --ignore-not-found   # before the InferenceService
kubectl delete -f kserve-vllm-s3.yaml --ignore-not-found
kubectl delete -f kserve-vllm.yaml
kubectl delete secret vllm-api-key -n mlops
# node consolidates away within ~1 minute of the last GPU pod terminating
```
