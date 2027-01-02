# ADR-018: Scale vLLM on requests in flight per replica, with a hand-written KEDA ScaledObject

## Status

Accepted. Written 2026-12-28 to record a decision made in November 2026
(pull request #213) and run on a cluster on 2026-12-23.

## Context

One vLLM replica holds one A10G. Past a certain load, requests wait in vLLM's
queue and the time to the first token grows. A second replica needs a second
GPU node, which on 2026-12-23 took minutes to serve, so the scaling decision
has to be early, has to hold once made, and must never be made by accident:
a wrong scale-out buys a GPU node, a wrong scale-in drops streams in flight.

KServe runs in RawDeployment mode ([ADR-003](003-rawdeployment-mode-kserve.md)),
so Knative's concurrency autoscaler is not available. The metrics that
describe load are vLLM's own, scraped by Prometheus:
`vllm:num_requests_running` and `vllm:num_requests_waiting`.

## Decision

1. **The signal is requests in flight per replica**: running plus waiting,
   summed over the replicas and divided by the replica count
   (`metricType: AverageValue`).
2. **The target is 24**, three quarters of `--max-num-seqs=32`. The
   HorizontalPodAutoscaler acts outside a 10% tolerance, so a second replica
   is asked for from 27 in flight and given up at 24 or fewer.
3. **A hand-written KEDA ScaledObject**
   ([`autoscaling.yaml`](../../examples/llm-inference/autoscaling.yaml)), with
   the InferenceService marked `serving.kserve.io/autoscalerClass: external`
   so that KServe creates no autoscaler of its own.
4. **Scale up at once, scale down after five minutes** under the target, one
   pod per minute.
5. **A failed query changes nothing.** After more than three failed queries
   the ScaledObject falls back to the replicas it has
   (`behavior: currentReplicas`). `ignoreNullValues` is off, so an empty
   result, which is what Prometheus returns when no pod is Ready, counts as a
   failed query and not as zero load.
6. **One to two replicas**, the limit of the GPU pool.

## Consequences

### Positive

- The decision holds. Adding a replica does not change the number of
  requests in flight, so 48 clients keep two replicas and 16 keep one. On
  2026-12-23 the HPA went to two replicas 8 seconds after 48 clients started
  and stayed there for the run
  ([session record](../evidence/session-2026-12-23/README.md), item 9).
- A broken metrics path did not take a replica away under load. With the
  trigger pointed at a dead port at two replicas, the ScaledObject showed its
  fallback and the replica count stayed at two
  (`autoscaling-failure-path.txt`, `autoscaling-timeline.txt` in that
  record). That it would not add one either follows from the manifest and was
  not exercised: the test ran at the maximum.
- The replica is asked for before the first one is full: 27 in flight against
  32 slots.

### Negative

- The signal reacts fast and the capacity does not. The second replica served
  6 min 18 s after the decision, and requests waited on the first replica
  until then: over that run 85% met a 1 s time-to-first-token target. The
  ScaledObject cannot fix that; a pre-pulled image or a warm node could, and
  neither has been tried.
- Scale-in cut requests off: 7 of 4,000 failed in the run across it. They
  are taken to be streams open on the removed pod; no capture ties them to
  it. The pod had the default 30 seconds to stop and no wait before
  SIGTERM. Since 2026-12-31 both containers wait 45 s in `preStop` and the
  pod has 75 s (`kserve-vllm.yaml`). On 2026-12-31 the same run finished
  4,000 of 4,000 with it
  ([session record](../evidence/session-2026-12-31/README.md), item 8): one
  run each way.
- The ScaledObject may show FALLBACK while no pod is Ready, including the
  first minutes after it is applied to a cold model. That is the cost of
  decision 5 and would look like a fault to someone who has not read the
  manifest. It is reasoned from the setting: the failure that was tested was
  a dead port, not an empty result, and no capture shows this case.
- The target is tied to `--max-num-seqs`. Changing one without the other
  moves the point at which a GPU node is bought. A unit test
  (`tests/unit/test_vllm_autoscaling.py`) checks the manifests against each
  other.
- The ScaledObject is not managed by KServe, so it is one more object to
  apply and remove by hand.
- KEDA's tested Kubernetes range for the chart in use ends at 1.36 and the
  cluster runs 1.37.

### Neutral

- The target was reasoned from `--max-num-seqs`, not tuned. One model (the
  1.5B), one request shape (512 input, 256 output tokens) and one session are
  behind it.
- The load for an autoscaling test has to come from inside the cluster:
  `kubectl port-forward` pins to one pod.

## Alternatives Considered

### Alternative 1: Queue depth (`vllm:num_requests_waiting`) alone

The first idea. **Why not chosen:** it does not hold a decision. The queue
empties the moment the second replica takes traffic, the autoscaler removes
the replica, and the queue returns. This was reasoned from how the metric
behaves, not observed on a cluster.

### Alternative 2: KServe's built-in `keda` autoscaler class

**Pros:** one object, managed by KServe.

**Why not chosen:** at v0.21 it passes the query, a threshold and the
stabilization windows, and has no fallback, no scale-down policy and no way
to treat an empty result as an error. Decision 5 cannot be written with it.

### Alternative 3: GPU utilisation from DCGM

**Why not chosen:** a GPU serving one long stream and a GPU serving thirty
both report high utilisation, so it does not say whether requests are
waiting. Not tried here.

### Alternative 4: A HorizontalPodAutoscaler on a custom metric without KEDA

**Why not chosen:** it needs a metrics adapter, which the platform does not
install, and has no equivalent of the fallback. Not tried here.

## References

- [`examples/llm-inference/autoscaling.yaml`](../../examples/llm-inference/autoscaling.yaml)
  and the "Autoscaling" section of
  [`examples/llm-inference/README.md`](../../examples/llm-inference/README.md)
- [Session record, 2026-12-23](../evidence/session-2026-12-23/README.md):
  item 9 and finding 3
- Run documents: `examples/llm-inference/results/autoscaling-*.json`
