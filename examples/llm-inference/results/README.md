# Benchmark results

GPU session of 2026-11-29, the first on the vLLM v0.32 path: vLLM v0.32.0 on
one spot g5.xlarge (NVIDIA A10G 24 GB, eu-west-1) per model, EKS 1.37, NVIDIA
driver 580.178.04. Every request in every run succeeded (0 errors in 1,080
timed requests). The method and its limits are below; read them before quoting
a number.

## Summary

512 input tokens, 256 output tokens, all three models at concurrency 4:

| Model | Output tok/s | TTFT p50 / p95 | TPOT p50 | $/Mtok out | Highest concurrency inside the target |
|---|---|---|---|---|---|
| Qwen2.5-7B-Instruct, bf16 | 114 | 0.55 s / 0.59 s | 33.1 ms | 1.76 | 4 (114 tok/s, 1.76 USD) |
| Qwen2.5-7B-Instruct-AWQ (4-bit) | 310 | 0.54 s / 0.61 s | 10.8 ms | 0.65 | 8 (534 tok/s, 0.38 USD) |
| Qwen2.5-1.5B-Instruct, bf16 | 440 | 0.22 s / 0.23 s | 8.3 ms | 0.46 | 16 (1,463 tok/s, 0.14 USD) |

The last column is the highest tested concurrency where every request met the
goodput target (TTFT <= 1000 ms and TPOT <= 100 ms). Read it with care: bf16
missed concurrency 8 by 2 of 24 requests, in the run where one round stalled
(see below; not rerun), and AWQ passed it with a TTFT p95 of 0.99 s, 12 ms
inside the target. At equal concurrency AWQ is 2.2x to 3.0x bf16. The 1.5B
model was not saturated at 16, the highest level tested.

These are closed-loop numbers with requests arriving in simultaneous bursts,
24 to 48 requests per point. $/Mtok is the spot price of the GPU node
(0.72 USD/hour) over output tokens, with the GPU busy at that rate all hour: a
floor for the node alone. TTFT includes about 100 ms of client path
(port-forward and sidecar).

Full tables per model: [bf16.md](bf16.md), [awq.md](awq.md), [1p5b.md](1p5b.md)
(JSON next to each). The short version, in one page: [FINDINGS.md](FINDINGS.md).

![Output tokens per second against concurrency for the three models, 512 input and 256 output tokens](throughput-512-256.svg)

The chart is the 512:256 rows of the three tables, drawn by
`scripts/benchmark/results_chart.py`; a test keeps the committed file in step
with the JSON. The hollow marker is the stalled point described below.

### What the runs show

- **AWQ against bf16, same 7B model.** Single-stream decode is 88 against 30
  tokens/s (3.0x). At concurrency 16 the gap is 2.5x on 128-token prompts,
  2.2x at 512 and 1.5x at 2048, where prefill takes a larger share. The
  weights take 5.3 GiB instead of 14.3 GiB, which leaves the KV cache room
  for 252k tokens instead of 85k. vLLM picked the Marlin kernel for the AWQ
  layers. Output quality was not measured here; this is a throughput and cost
  comparison only.
- **1.5B against 7B, both bf16.** 3.7x to 3.9x the output throughput (the odd
  point below aside). At 512:256, concurrency 16, TTFT p50 is 0.34 s where
  the 7B models are at 1.1 s; the 1.5B model reaches 1.0 s only with
  2048-token prompts at concurrency 16.
- **Long prompts and bursts.** With 2048-token prompts arriving 16 at a time,
  TTFT p50 is 2.4 s (bf16) and 4.0 s (AWQ): all 16 prefills queue behind each
  other. That is the burst worst case this harness produces; on that shape
  only concurrency 1 keeps every request inside the target for the 7B models.
- **Prefix cache.** The measured hit rate is 12.3% on the 128-token shape,
  3.1% at 512 and 0.8% at 2048: one 16-token block, the chat-template
  preamble, and nothing else.
- **One odd point.** bf16 at 512:256, concurrency 8 reports 167 tokens/s and
  an end-to-end p95 of 17.7 s, below the trend between concurrency 4 (114)
  and 16 (382). One round stalled; the cause was not found (a port-forward
  hiccup is the likely one) and the point was not rerun.

### Cross-check against `vllm bench serve`

AWQ model, 512:256, concurrency 8, 24 requests, run inside the predictor
container straight against vLLM
([awq-vllm-bench-crosscheck.txt](awq-vllm-bench-crosscheck.txt)):

| | Output tok/s | Median TTFT | Median TPOT |
|---|---|---|---|
| `llm_bench.py` (laptop, port-forward, sidecar) | 533.6 | 677 ms | 12.4 ms |
| `vllm bench serve` (in the pod, loopback) | 537.9 | 692 ms | 12.2 ms |

The two agree within 3%. Its TTFT is not lower despite the shorter path; its
random prompts averaged 541 tokens against the harness's 509, and it reports
a peak of 16 concurrent requests, either of which may be why.

### Cold start

From `docs/evidence/session-2026-11-29/vllm-cold-start.txt`:

| Model | Node launch to Ready | Of which image pull | Model load (download included) | Startup probe used |
|---|---|---|---|---|
| Qwen2.5-7B-Instruct-AWQ | 8 min 37 s | 4 min 48 s | 70 s | 2 min 55 s of 15 min |
| Qwen2.5-7B-Instruct, bf16 | 11 min 05 s | 4 min 50 s | 219 s | 5 min 24 s of 15 min |
| Qwen2.5-1.5B-Instruct (apply to Ready on a warm node, image cached) | 1 min 33 s | none | 24 s | about 1 min |

The startup probe runs from container start, after the image pull.

## Method

- **Hardware:** one g5.xlarge (NVIDIA A10G 24 GB, spot, eu-west-1) per
  InferenceService, vLLM version as pinned in `../kserve-vllm.yaml`.
- **Path:** `llm_bench.py` on a laptop, through `kubectl port-forward` and
  the pod's nginx sidecar. Every latency includes both hops; each report
  records the round trip of `GET /health` over the same path so the share is
  visible.
- **Load:** closed loop. Each of N workers sends its next request when the
  previous one returns. All workers start together and, with fixed output
  lengths, finish together, so arrivals come in bursts of N: TTFT here is
  burst TTFT, the worst case for prefill, not the TTFT of evenly spread
  traffic.
- **Sweep:** input:output lengths 128:128, 512:256 and 2048:256 tokens at
  concurrency 1, 4, 8 and 16, three models. Two sweeps ran at a time on
  separate nodes, driven from the same laptop: bf16 next to AWQ, then next
  to the 1.5B model, which took over the AWQ node. Each point sends whole rounds of its
  concurrency, at least three and at least 24 requests (48 at concurrency
  16), after one untimed warm-up request per shape.
- **Prompts:** synthetic filler sized against the endpoint's own
  `usage.prompt_tokens` (chat template included). Each prompt starts with a
  random tag, so the prefix cache can reuse only the chat-template preamble
  in front of the user text. The "cache hit" column is the measured share of
  prompt tokens served from cache, from vLLM's `prefix_cache_hits` and
  `prefix_cache_queries` counters; expect a larger share on the 128-token
  shape, where the preamble is a bigger part of the prompt. `ignore_eos`
  forces each reply to the full output length. The ISL and OSL columns are
  the measured means, not the targets.
- **Failures:** a request fails on an HTTP error, an error chunk in the
  stream, a stream without a usage block, or an output length other than the
  one asked for. Failed requests count in ok/err and against goodput, and
  are left out of the latency and throughput figures.
- **Metrics:**
  - TTFT: time to the first streamed chunk with non-empty content.
  - TPOT: (end-to-end time minus TTFT) / (output tokens minus 1).
  - tok/s out and in: tokens of successful requests divided by the wall-clock
    time of the level.
  - Goodput: requests per second with TTFT <= 1000 ms and TPOT <= 100 ms (the
    harness defaults; the report header states the targets used).
  - Percentiles: linear interpolation between ranks. With 24 to 48 requests a
    p95 is close to the second- or third-worst request; it compares
    configurations, it is not a production tail.
  - $/Mtok out: spot price per hour / output tokens per hour. The headline.
  - $/Mtok blended: the same over input plus output tokens. It prices a
    prompt token like a generated one, so it falls as prompts get longer.
- **Cost basis:** the spot price of the node during the run, passed as
  `--gpu-hourly-usd`, with the GPU assumed busy at that concurrency for the
  whole hour. That is a floor for the GPU node alone: no idle time, no
  cluster baseline, no second replica.
- **Cross-check:** one point per session against `vllm bench serve` (command
  and expected differences in `../README.md`).
