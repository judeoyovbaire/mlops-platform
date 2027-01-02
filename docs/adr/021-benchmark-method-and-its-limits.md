# ADR-021: Benchmark method: closed-loop sweeps, priced at the spot floor

## Status

Accepted for the first benchmark (2026-11-29). Written 2026-12-28. The
changes planned for the second version are listed under "What version 2
changes"; none of them has run.

## Context

The repository's headline is a table of throughput, latency and cost per
million output tokens for three model configurations on one GPU. A number
like that is only worth reading if the method is stated and its limits are
stated next to it. The first GPU session was short (the two GPU nodes ran for
about 33 minutes) and was driven from a laptop.

## Decision

1. **Own harness, cross-checked.** `scripts/benchmark/llm_bench.py` produces
   the numbers. One point is run again with `vllm bench serve` inside the
   pod. That was done once, on 2026-11-29; the intent is one point per
   session, and the 2026-12-23 session did not repeat it.
2. **Closed loop.** Each of N workers sends its next request when the
   previous one returns. All workers start together and, with fixed output
   lengths, finish together, so requests arrive in bursts of N.
3. **A fixed sweep**: input:output lengths 128:128, 512:256 and 2048:256
   tokens at concurrency 1, 4, 8 and 16. Each point sends whole rounds, at
   least three and at least 24 requests (48 at concurrency 16), after one
   untimed warm-up request per shape.
4. **Synthetic prompts**, sized against the endpoint's own
   `usage.prompt_tokens`, each starting with a random tag so the prefix cache
   can reuse only the chat-template preamble. `ignore_eos` forces the full
   output length.
5. **Through the path a client uses**: the pod's nginx sidecar
   ([ADR-020](020-route-allowlist-in-front-of-vllm.md)).
6. **Goodput against a stated target**: time to first token at most 1000 ms
   and time per output token at most 100 ms. The headline table is the
   512:256 shape at concurrency 4; next to it, for each model, is the highest
   tested concurrency where every request met the target, which is the price
   to read.
7. **Cost is the spot price of the GPU node over output tokens**, with the
   GPU assumed busy at that rate for the whole hour.
8. **Results are committed as JSON**; the tables and the chart are drawn from
   it, and a test keeps the chart in step.

## Consequences

### Positive

- The comparison between configurations is fair: same GPU, same shapes, same
  load pattern, same day.
- The harness agrees with vLLM's own tool. On one point (AWQ, 512:256,
  concurrency 8) it reported 533.6 output tokens per second against 537.9,
  within 3%
  ([`awq-vllm-bench-crosscheck.txt`](../../examples/llm-inference/results/awq-vllm-bench-crosscheck.txt)).
- Every number in the tables traces to a JSON file in
  [`examples/llm-inference/results/`](../../examples/llm-inference/results/).
  The cold-start, memory and cross-check figures quoted beside them come
  from captures of the 2026-11-29 session.

### Negative

These are the limits. They are repeated wherever the numbers are quoted.

- **The latencies are a burst worst case, not steady traffic.** With
  2048-token prompts arriving 16 at a time, all 16 prefills queue behind each
  other. Nothing here says how the service behaves at a steady arrival rate.
- **The samples are small.** With 24 to 48 requests a p95 is close to the
  second- or third-worst request. It compares configurations; it is not a
  production tail.
- **The price is a floor for the GPU node alone**: no idle time, no cluster
  baseline, no second replica. The node's share grows with one over the
  utilisation.
- **Output quality was not compared.** The table cannot say that the
  quantized model should be served, only what it costs.
- **The 2026-11-29 numbers include a laptop and a port-forward**: about
  100 ms of the time to first token is client path. One point (bf16, 512:256,
  concurrency 8) stalled for one round, probably there; rerun on 2026-12-31
  it did not stall.
- **The sweep stops at concurrency 16**, where the 1.5B model was not
  saturated.
- **Synthetic prompts say nothing about a real workload's cache hit rate.**
  The measured rate (0.8% to 12.3%) is the chat-template preamble.
- **One price and one GPU label per run.** In the 2026-12-23 autoscaling
  runs two nodes of different sizes served and the run documents priced one
  ([session record](../evidence/session-2026-12-23/README.md), finding 1).

### Neutral

- One session, one day, one region, spot nodes. No run has been repeated on
  another day.

## What version 2 changes

The first two ran on 2026-12-31
([results](../../examples/llm-inference/results/README.md#second-session-2026-12-31),
[session record](../evidence/session-2026-12-31/README.md)); the third did
not, and the fourth is not built. The first two are what the 2026-12-23
session record lists as open under JDH-376; the last two follow from the
limits above and are proposed here.

- An open-loop mode: arrivals at a set rate, swept until the service
  saturates, next to the burst numbers. The mode is in the harness
  (`--arrival-rate`, Poisson arrivals) and its unit tests. Run on
  2026-12-31 against both 7B models, past saturation, from a laptop; three
  bf16 levels were spoiled by stalls between the harness and vLLM, which is
  the limit the next item is there to remove.
- The stalled point rerun, and the two 7B models run again. Done on
  2026-12-31: the point did not stall, and TPOT matched 2026-11-29 within
  0.5 ms at 23 of 24 points.
- The harness as a Job inside the cluster for the sweep, which takes the
  laptop and the port-forward out of the path. The signed `llm-bench` image
  and `bench-job.yaml` already did this for the autoscaling runs on
  2026-12-23. The file now has an open-loop sweep Job for each 7B model;
  neither has run: the cluster refused the image on 2026-12-31 (a signature
  format the policy did not read, changed since).
- A price that follows the nodes that served.

A comparison of output quality is on the roadmap in the top-level README. It
needs a method of its own and is not part of this one. Until there is one,
the table stays a throughput and cost comparison.

## Alternatives Considered

### Alternative 1: `vllm bench serve` as the source of the numbers

**Pros:** maintained with vLLM; no code of our own.

**Why not chosen:** it is kept as the check. The table needs the cost column,
the goodput target and the committed JSON the chart is drawn from, measured
through the sidecar. A second tool that agrees within 3% is worth more as a
check than as a replacement.

### Alternative 2: Another benchmark tool (GenAI-Perf, GuideLLM and others)

**Why not chosen:** not tried.

### Alternative 3: Open loop from the start

**Pros:** the latencies would describe steady traffic.

**Why not chosen:** the first session needed a comparison between three
configurations on a short spot window, and a closed-loop sweep gives one
point per concurrency level in a known number of requests. It is the first
change in version 2.

### Alternative 4: Price at on-demand rates, or with the cluster baseline

**Why not chosen:** the spot price is what was paid. A full serving cost
needs a utilisation figure that no session has measured; stating a floor and
calling it one is the honest form of what is known.

## References

- [`examples/llm-inference/results/README.md`](../../examples/llm-inference/results/README.md),
  "Method"
- [`examples/llm-inference/results/FINDINGS.md`](../../examples/llm-inference/results/FINDINGS.md)
- [Session record, 2026-11-29](../evidence/session-2026-11-29/README.md)
