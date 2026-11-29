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

Each pod runs vLLM on `127.0.0.1:8000` behind an nginx sidecar on `:8080`.
The sidecar forwards `/v1/` (vLLM checks the API key there), `GET /health`
and `GET /metrics`, and answers 404 for everything else. vLLM serves
`/invocations`, `/pause`, `/abort_requests`, `/tokenize` and other routes
without a token (its `docs/usage/security.md` says not to rely on `--api-key`
alone); the sidecar does not forward them. This is a route allowlist, not a
second authentication layer: `/health` and `/metrics` stay open by design,
`/v1` is protected by vLLM's own key check, and anyone who can
`kubectl exec` or port-forward into the pod still reaches vLLM on loopback.
It has been tested with podman against a stand-in upstream; the first GPU
session checks it on the cluster (runbook, "JDH-421 checks"). Benchmark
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

## Autoscaling (prepared, not yet run)

`autoscaling.yaml` scales `llm-qwen-1p5b` from one replica to two with KEDA
(installed by the platform, `aws-platform/autoscaling.tf`). It has been
checked against the manifests in unit tests, against the KEDA 2.21.1 CRD and
against the chart with `helm template`; it has not run on a cluster.
Everything below is what the next GPU session is expected to show, not a
result.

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
`llm-bench` image, four runs picked by label and run one at a time:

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

The request counts (1,760, 12,000, 4,512 and 4,000) are sized from the one
measured rate there is, 5.7 requests per second at 512:256 and 16 clients on
2026-11-29, and from extrapolations of it for 48 clients: about 10 per
second on one replica and 15 on two. Those two are guesses, and the harness
has no duration option, so check the wall clock rather than trust the
counts. Run 2 reports one set of numbers for a period that starts on one
replica and ends on two; the board's latency panels show the two phases
apart. With two replicas the "cache hit" column is not meaningful: the
harness reads the counters before and after from whichever replica the
Service picks.

What to expect: the scale-out decision within about 30 seconds of the load
rising (15 s scrape, 15 s autoscaler sync), then about ten minutes before
the second replica serves (on 2026-11-29 a cold start took that long, half
of it the image pull), during which requests wait on the first. Scale-in
comes five minutes after load drops to the target or under. Requests in
flight on the removed pod may be cut off (the pod gets the default 30
seconds to stop); run 4's failure count shows whether they were.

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
kubectl delete -f kserve-vllm.yaml
kubectl delete secret vllm-api-key -n mlops
# node consolidates away within ~1 minute of the last GPU pod terminating
```
