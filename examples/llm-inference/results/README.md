# Benchmark results

No results are committed yet. The numbers land here after the first GPU
session: one `*.json` and one `*.md` per configuration, written by
`scripts/benchmark/llm_bench.py`, plus the summary table and findings below.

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
  concurrency 1, 4, 8 and 16. Each point sends whole rounds of its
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

## Summary

Filled in from the session:

- One table: per configuration at 512:256, the best concurrency that still
  meets the goodput target, with TTFT p50/p95, TPOT p50, tok/s out and
  $/Mtok out.
- The cross-check: harness and `vllm bench serve` side by side for 512:256 at
  concurrency 8.
- Cold-start time per model (node ready, image pulled, model loaded) and the
  AWQ kernel line from the vLLM log (JDH-421).
- What AWQ bought on the A10G, and what the 1.5B model bought over the 7B.
