# Findings: three Qwen2.5 configurations on one A10G

One page on what the benchmark sessions showed. Sections 1 to 3 were
measured on 2026-11-29 with vLLM v0.32.0, each model alone on a spot
g5.xlarge (NVIDIA A10G 24 GB, 0.72 USD/hour); section 4 on 2026-12-23 and
section 5 on 2026-12-31. The full tables, the method and its limits are in
[README.md](README.md); every number in sections 1 to 5 comes from the JSON
files next to it or in [2026-12-31/](2026-12-31/). Section 6 is the bill,
from the sessions' evidence records.

![Output tokens per second against concurrency for the three models, 512 input and 256 output tokens](throughput-512-256.svg)

The chart is drawn from the JSON by `scripts/benchmark/results_chart.py`.

## 1. What AWQ bought on an A10G

Same model (Qwen2.5-7B-Instruct), 4-bit AWQ against bf16:

| | bf16 | AWQ 4-bit | Ratio |
|---|---|---|---|
| Single-stream decode | 30 tok/s | 88 tok/s | 3.0x |
| Output tok/s, 512:256, concurrency 4 | 114 | 310 | 2.7x |
| Output tok/s, 512:256, concurrency 16 | 382 | 826 | 2.2x |
| Output tok/s, 2048:256, concurrency 16 | 244 | 363 | 1.5x |
| Weights in GPU memory | 14.3 GiB | 5.3 GiB | |
| KV cache room | 85k tokens | 252k tokens | 3.0x |
| Model load, download included | 219 s | 70 s | |

- **It bought decode speed.** The gain is largest where decoding dominates
  and shrinks as prompts get longer: 1.5x with 2048-token prompts at
  concurrency 16, where prefill takes a larger share.
- **It did not buy a faster first token.** TTFT p50 at 512:256, concurrency 4
  is 0.54 s against 0.55 s. With 2048-token prompts arriving 16 at a time,
  AWQ's TTFT p50 is worse (4.0 s against 2.4 s).
- **It bought one more concurrency step inside the latency target** (TTFT at
  most 1 s, TPOT at most 100 ms): 8 instead of 4 on 512:256. The margin is
  thin: AWQ's TTFT p95 at 8 is 0.99 s.
- **Output quality was not measured.** Until it is, this is a throughput and
  cost comparison, not a recommendation to serve the quantized model.

## 2. Cost per million output tokens

Spot price of the GPU node over output tokens, 512:256:

| Model | Concurrency 1 | Concurrency 4 | Highest concurrency inside the target |
|---|---|---|---|
| Qwen2.5-7B, bf16 | 6.68 USD | 1.76 USD | 1.76 USD (at 4) |
| Qwen2.5-7B, AWQ 4-bit | 2.27 USD | 0.65 USD | 0.38 USD (at 8) |
| Qwen2.5-1.5B, bf16 | 1.74 USD | 0.46 USD | 0.14 USD (at 16, not saturated) |

- **Batching and quantization each move the price several-fold.** Inside the
  latency target, bf16 falls 3.8x from concurrency 1 to 4 (6.68 to 1.76 USD),
  and AWQ takes it a further 4.7x (to 0.38 USD at concurrency 8), because it
  is faster at equal concurrency (2.2x to 3.0x, the stalled point aside) and
  holds the target one step higher.
- **The price that counts is the one at the highest load that still meets
  the latency target**, the last column. Past it the cost per token keeps
  falling while users wait longer.
- **These are floors.** The GPU is assumed busy at that rate for the whole
  hour, and the price covers the GPU node only: no idle time, no cluster
  baseline, no second replica. The GPU node's share grows with one over the
  utilisation; the baseline and any extra replica come on top.
- **The smaller model is the cheapest lever** when the task allows it: 3.7x
  to 3.9x the 7B bf16 throughput on the same GPU.

## 3. Spot behaviour

- **No interruption of a GPU node was observed.** The two g5.xlarge nodes ran
  for about 33 minutes; this session says nothing about how often spot A10G
  capacity is reclaimed.
- **Karpenter acts on an interruption notice.** Shown on 2026-11-21 with an
  AWS FIS spot interruption on a CPU spot node: cordon and drain started 23
  seconds after the experiment began and the node was gone inside 50 seconds,
  before the two-minute termination
  ([evidence](../../../docs/evidence/session-2026-11-21/README.md)). That
  proves the interruption queue and Karpenter's controller. The node belonged
  to a CPU pool that has since been removed; the same test on a GPU node with
  vLLM serving has not been run.
- **What an interruption would cost a single replica** follows from the cold
  start, not from a test: a new node took 8 min 37 s (AWQ) to 11 min 05 s
  (bf16) to serve, of which about 4 min 50 s is the image pull, and that
  assumes replacement spot capacity is there. Draining within two minutes
  does not help a service with one replica. A pre-pulled image would shorten
  the gap by the pull time; a second replica would cover it, unless both
  nodes are reclaimed together.
- **The 8-vCPU spot quota, not the price, was what blocked a node in this
  session.** Karpenter first launched a g5.2xlarge, which used the whole
  quota, so the second node failed. The pool was limited to g5.xlarge by
  hand during the session and then in Terraform. Since 2026-12-23 it takes
  g5.xlarge to g5.4xlarge again, with the spot quota raised to 32 vCPU.

## 4. What the second replica cost

The autoscaling runs of 2026-12-23, the 1.5B model at 512:256
([autoscaling](../README.md#autoscaling),
[evidence](../../../docs/evidence/session-2026-12-23/README.md)):

![Requests in flight against the target, and replicas counted by the HPA and Ready, over the four autoscaling runs of 2026-12-23](autoscaling-timeline.svg)

The chart is drawn from the session's captures by
`scripts/benchmark/autoscaling_chart.py`. It shows the HPA's reading about
every 20 seconds, not the Prometheus series, and one TTFT figure per run:
TTFT was not sampled over time. The replica count is the one the HPA
reported, which follows a decision by up to 40 seconds.

- **The second node was a dearer size.** The first replica ran on a g5.xlarge
  at 0.66 USD per hour; Karpenter launched a g5.2xlarge at 0.95 for the
  second, so two replicas cost 1.61 USD per hour, 2.4 times one. (Spot
  prices by zone as listed during the session, not a bill.)
- **Per token it came out level, at unequal load.** Two replicas under 48
  clients produced 2.5 times the tokens of one replica under 16, for 0.117
  USD per million output tokens against 0.121. That is 24 clients per
  replica against 16, and one replica at 16 was not saturated: the level
  price comes from the heavier load as much as from the second node. At the
  first run's rate per replica, two nodes would be about 0.148 USD
  (arithmetic, not a run). The run documents say 0.048, because the harness
  takes one price and was given the first node's. With a second g5.xlarge at
  the eu-west-1b price it would have been 0.101; that too is arithmetic.
- **29 % of what the second node cost bought no serving.** The instance
  existed for 27 min 58 s (0.44 USD) and its replica served for 19 min 51 s
  of that. The rest is the start, during which requests queued on the first
  replica, and the minutes between the scale-in and the termination.
- **One replica at 48 clients was not measured on its own**, so there is no
  figure for what the second replica saved in latency at equal load, only
  run 2's mixed one: 85 % of requests inside the latency target across the
  scale-out, 99.9 % once both served.

## 5. Under a steady arrival rate

Measured on 2026-12-31, a second session on the same instance type
([tables and caveats](README.md#second-session-2026-12-31)). Requests
arrived at Poisson times at a set rate, 512 input and 256 output tokens,
180 seconds per rate.

- **AWQ served about 4.3 requests per second and bf16 about 2.3**, which is
  1,092 and about 594 output tokens per second, with vLLM's limit on
  concurrent requests (`--max-num-seqs`) at 32, the only value tried. Past
  that vLLM runs 32 at once and queues the rest: at 6 requests per second
  AWQ's TTFT p50 was 29 s.
- **Well under its ceiling, median TTFT hardly moves with the rate.** AWQ's
  TTFT p50 stayed between 0.60 and 0.64 s from 0.5 to 3 requests per second,
  and about 0.46 s of that was the client's link that evening; p95 rose
  from 0.67 to 0.92 s over the same range and was 2.09 s at 4. bf16 is only
  shown to 0.75. The burst figure at the same throughput as AWQ at 3 (16
  clients starting together) is 1.53 s. The
  burst numbers in sections 1 and 2 are a worst case for latency, as they
  say; they are not what evenly spread traffic sees.
- **The closed loop's throughput at 16 clients was not the ceiling.** AWQ did
  766 output tokens per second at 16 clients that evening and 1,092 under
  steady arrivals.
- **What it cost at those rates:** 0.20 USD per million output tokens for AWQ
  at 4 requests per second and 0.88 at 1, at 0.6596 USD per hour. A GPU that
  is not busy costs the same per hour.
- **Limits.** The sweeps ran from a laptop through a port-forward with a
  0.45 to 0.5 s round trip, and three bf16 levels (1, 1.5 and 2 per second)
  were spoiled by stalls on that path. For bf16 nothing is measured between
  0.75 requests per second, served cleanly, and its ceiling.

## 6. What a session costs beyond the GPU

The three sessions with GPU nodes and a bill by usage type, from Cost
Explorer (unblended, final; the records are linked from the dates):

| Session | Day's bill | GPU nodes | NAT gateway data | Transfer between zones |
|---|---|---|---|---|
| [2026-11-29](../../../docs/evidence/session-2026-11-29/README.md) | 5.74 USD | 0.87 USD | 3.28 USD, 68.2 GB | 0.77 USD |
| [2026-12-23](../../../docs/evidence/session-2026-12-23/README.md) | 6.22 USD | 1.75 USD | 2.44 USD, 50.9 GB | 1.04 USD |
| [2026-12-31](../../../docs/evidence/session-2026-12-31/README.md) | 6.85 USD | 2.32 USD | 2.75 USD, 57.3 GB | 0.34 USD |

- **The NAT gateway's data charge was larger than the GPU nodes in all
  three.** It is 0.048 USD for each GiB that crosses the gateway (the bill
  calls the unit GB). The nodes sit in private subnets, so what they
  download from the internet crosses it; only S3 in the region goes around
  it, through a gateway endpoint the last two sessions had.
- **The data arrives when GPU nodes and models start.** On 2026-12-31 the
  gateway's byte counts were saved in 5-minute steps: 61.40 GB came in
  (57.18 GiB, against 57.26 billed), and all but 0.02 GB of it in four
  stretches. They coincide with the end of the deploy (3.24 GB), the two 7B
  predictors starting on two new nodes (42.06 GB, the first two minutes of
  it still the deploy), the 1.5B model loading on a node that already had
  the image (3.20 GB), and the scale-out to a third node (12.88 GB).
- **A new GPU node costs about 0.43 USD in data before it serves, by
  inference.** If the third stretch was the 1.5B weights, as its timing
  says, the scale-out stretch less that one leaves 9.68 GB, 9.01 GiB, for
  what the third node pulled, most of it the vLLM image; no capture lists
  what was fetched. That is two thirds of an hour of the GPU (0.655 USD
  billed per hour that day), and it would be paid again for every node a
  scale-out adds: one node was costed, not three.
- **The prices per million tokens in sections 2, 4 and 5 leave this out.**
  They divide the GPU's hourly price by tokens produced. For a replica
  that serves for hours the data charge is small beside it; for a session
  of a few hours, or a replica added for twenty minutes, it is not.
- **Nothing has been done about it yet.** The weights can come from S3
  through the gateway endpoint, which is free, and that path has served the
  1.5B model only. The image comes from Docker Hub on every new node.
  Staging the 7B models and serving the image from inside the account have
  not been run.

## What is not known yet

- Output quality of AWQ against bf16.
- What the NAT gateway's data was, file by file (section 6 reads it from
  the timing), and what a session costs with the weights and the image
  kept off the gateway.
- Where bf16 stops keeping up under a steady arrival rate, between 0.75
  and about 2.3 requests per second (section 5).
- The same open-loop sweeps from inside the cluster, without a laptop and a
  port-forward in the path.
- Variance: every point is one run of 24 to 48 requests, or one 180-second
  level.
- Scaling from one replica to two under load was run on 2026-12-23
  ([autoscaling](../README.md#autoscaling),
  [evidence](../../../docs/evidence/session-2026-12-23/README.md)): the second
  replica served 6 min 18 s after the decision, and about 8 minutes after
  it on 2026-12-31. Not known yet: why the second was slower, and the same
  with a pre-pulled image. Scale-in is measured: 7 of 4,000 requests failed
  in the run across it on 2026-12-23, and none of 4,000 on 2026-12-31 with
  a 45 s wait before the pod stops. One run each way.
