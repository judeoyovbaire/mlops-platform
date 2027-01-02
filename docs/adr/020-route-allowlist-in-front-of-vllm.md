# ADR-020: A route allowlist in front of vLLM, with vLLM on loopback

## Status

Accepted. Written 2026-12-28 to record a decision made in November 2026
(pull request #209) and checked on a cluster on 2026-11-29.

## Context

vLLM's `--api-key` protects the OpenAI routes under `/v1`. The same server
also answers `/invocations`, `/pause`, `/abort_requests`, `/tokenize` and
other routes without a token, and its own security documentation says not to
rely on `--api-key` alone. Inside the cluster any pod that can reach the
predictor's Service can call them.

The platform has no service mesh ([ADR-007](007-skip-service-mesh.md)) and no
ingress or gateway in front of the model. NetworkPolicies work on addresses
and ports, not on paths, and their enforcement is off by default.

## Decision

1. **vLLM listens on `127.0.0.1:8000`**, so nothing outside the pod reaches
   it directly.
2. **An nginx sidecar on `:8080` is the pod's serving port.** It forwards
   `/v1/` (vLLM checks the key there), `GET /health` for the kubelet and
   `GET /metrics` for Prometheus. Everything else answers 404.
3. **A path that nginx could read differently from vLLM is refused with
   400**: a segment starting with a dot, a doubled slash, percent-encoding or
   a matrix parameter. No OpenAI route needs any of them.
4. **The configuration is one ConfigMap**, `vllm-route-allowlist`, shared by
   all the vLLM services
   ([`kserve-vllm.yaml`](../../examples/llm-inference/kserve-vllm.yaml)).

It is a route allowlist. It is not a second authentication layer.

## Consequences

### Positive

- The unauthenticated routes are not reachable through the Service. On
  2026-11-29, from a pod in another namespace, `/invocations`, `/pause`,
  `/tokenize`, `/abort_requests` and `/version` answered 404,
  `/v1/../invocations` answered 400, `/v1/chat/completions` answered 401
  without the key and 200 with it, and vLLM's own port refused the connection
  on the pod IP
  ([`route-allowlist-checks.txt`](../evidence/session-2026-11-29/route-allowlist-checks.txt)).
- New routes in a later vLLM release are closed until someone opens them.
- It does not depend on a mesh, a gateway or NetworkPolicy enforcement.

### Negative

- `/health` and `/metrics` stay open to anything that can reach the pod, by
  design. The metrics include the served model name and request counts.
- Anyone who can `kubectl exec` or port-forward into the pod still reaches
  vLLM on loopback. This guards the network path, not the Kubernetes API.
- One more container per pod, and one more image. It comes from the
  publisher allowlist, pinned by tag and digest, and is not
  signature-verified.
- Every request takes one more hop. The benchmark numbers include it, which
  is what a client of the endpoint sees; its cost was not measured on its
  own.
- An API route outside `/v1/` that a client needs later has to be added by
  hand.

### Neutral

- The check from another namespace was made once, on 2026-11-29. On
  2026-12-23 the routes were checked from inside the pod only.
- If a gateway is added in front of the model later, this stays: in-cluster
  clients that go to the Service would not pass through the gateway.

## Alternatives Considered

### Alternative 1: `--api-key` alone

**Why not chosen:** it does not cover the routes listed above, and vLLM's
documentation says so.

### Alternative 2: NetworkPolicy alone

**Why not chosen:** it decides who may connect, not which path they may
call. A client allowed to call `/v1` would also be allowed to call `/pause`.

### Alternative 3: Path rules at a gateway or an ingress

**Why not chosen:** there is none. Gateway API with the Inference Extension
is planned as the routing layer; it would not cover clients inside the
cluster that call the Service directly.

### Alternative 4: A service mesh with path-level authorization

**Why not chosen:** [ADR-007](007-skip-service-mesh.md). A mesh for one rule
on one workload is out of proportion.

## References

- "What deploys" in
  [`examples/llm-inference/README.md`](../../examples/llm-inference/README.md)
- [Session record, 2026-11-29](../evidence/session-2026-11-29/README.md)
  (JDH-421) and
  [`route-allowlist-checks.txt`](../evidence/session-2026-11-29/route-allowlist-checks.txt)
- [Session record, 2026-12-23](../evidence/session-2026-12-23/README.md),
  item 3 and "Not done"

## Amendment (2027-01-02)

The Context says NetworkPolicy enforcement is off by default. Since January 2027 it
is on by default (`enable_network_policy`), after three sessions with it on.
The decision here does not change.
