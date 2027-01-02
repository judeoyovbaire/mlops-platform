# ADR-019: Serve model weights from S3 against a manifest digest pinned in git

## Status

Accepted for one service, `llm-qwen-1p5b-s3`. Written 2026-12-28 to record a
decision built in November 2026 (pull requests #219 and #220, with a
placeholder for the digest), completed when the real digest was pinned on
2026-12-07 (pull request #237), and run on a GPU on 2026-12-23. The three benchmark services still download from the Hugging
Face Hub at start.

## Context

Images in this platform are pinned and, for the ones built here, signed and
verified at admission ([ADR-008](008-supply-chain-security.md)). Model weights
had no equivalent. The benchmark services pin a Hub commit, which fixes what
is asked for, and then trust the Hub and the network at every pod start. A
pod that can reach the Hub can also reach the rest of the internet.

The question was what a GPU pod should trust when it loads several gigabytes
it cannot inspect, and whether it can start with no route to the Hub.

## Decision

1. **Stage once, from a pinned commit.** `scripts/weights/stage_weights.py`
   copies one Hub revision to the weights bucket under
   `models/<name>/<revision>/` and refuses a file that differs from what the
   Hub publishes for that commit.
2. **A manifest describes the copy.** `manifest.json` lists the size and
   SHA-256 of every file, in a fixed order and with no timestamp, so the same
   commit always gives the same manifest.
3. **Git holds the trust, not the bucket.** The SHA-256 of the manifest is
   written in
   [`kserve-vllm-s3.yaml`](../../examples/llm-inference/kserve-vllm-s3.yaml).
   Anyone can recompute it from the Hub with `--manifest-only`, without AWS
   access and without downloading the weights.
4. **An init container checks before vLLM starts.** `weights-fetch`, an image
   built and signed by this repository, compares the manifest with the pinned
   digest, downloads only the files it lists, hashes each one, and on any
   difference exits non-zero with the directory emptied.
5. **vLLM is offline.** It mounts the result read-only with the Hub client's
   offline switches set. Only the init container receives the read-only IAM
   role. With NetworkPolicy enforcement on, the pod's egress is S3 and STS
   only.

## Consequences

### Positive

- Write access to the bucket is not enough to change what a GPU loads: a
  replaced file fails its hash, and a replaced manifest fails the pinned
  digest. On 2026-12-23 a wrong pinned digest stopped the pod before vLLM
  started (`weights-wrong-digest.txt` in the
  [session record](../evidence/session-2026-12-23/README.md), item 4).
- The model was served with the Hub unreachable: under enforcement the pod
  got "Network is unreachable" for `huggingface.co` and reached S3 and STS
  (item 10 of that record).
- A change of model is a change in git: a new revision means a new digest in
  a reviewed pull request.

### Negative

- It is slower here, not faster. On a cold node fetch plus load took
  2 min 38 s from S3 against 2 min 08 s from the Hub for this 3.1 GB model:
  about half a minute bought integrity, not speed.
- Every session stages again. The bucket is destroyed with the cluster.
  Staging took 18 min 23 s of upload on 2026-12-23, over a phone hotspot.
- The verified copy lives in an `emptyDir`, so every new pod fetches and
  hashes again (about 40 seconds for this model). There is no node-local
  cache.
- The trust moves to the staging step and to git. The digest proves the
  bucket matches what the Hub published for that commit on the day it was
  computed (2026-12-07); it says nothing about whether those weights are
  safe to serve.
- Two more things to build and keep: the staging script and the signed
  fetch image.

### Neutral

- Shown for one model. The two 7B models have not been staged or served this
  way.
- The ungated models used here need no Hub token on either path.
- Enforcement of the egress rule is behind a flag that is off by default.

## Alternatives Considered

### Alternative 1: Download from the Hub at start, pinned to a commit

What the three benchmark services do.

**Pros:** nothing to stage; faster for this model.

**Why not chosen for this service:** the pod needs a route to the Hub at
every start, and nothing in the repository says what the bytes should be.

### Alternative 2: KServe's `storageUri` with its storage initializer

**Pros:** the standard KServe path; no image of our own.

**Why not chosen:** the check against a digest held in git is the point of
the exercise, and it had to fail closed in a way this repository can test.
Whether the storage initializer could be made to do the same was not
investigated.

### Alternative 3: Weights in an OCI image, signed like the other images

**Pros:** one supply chain for images and weights; Kyverno would verify the
signature at admission.

**Why not chosen:** not tried. It would put multi-gigabyte layers in the
registry and in every image pull, and the vLLM image pull is already the
longest part of a cold start (assumed from timings; no capture shows it).

### Alternative 4: Trust the bucket (IAM and bucket policy only)

**Why not chosen:** it makes everyone with write access to the bucket able to
change what a GPU loads.

## References

- "Serving from staged weights" in
  [`examples/llm-inference/README.md`](../../examples/llm-inference/README.md)
- "Supply chain, model weights" in [`docs/architecture.md`](../architecture.md)
- [Session record, 2026-12-23](../evidence/session-2026-12-23/README.md):
  items 3, 4, 5 and 10
- `scripts/weights/stage_weights.py`, `scripts/weights/fetch_weights.py`

## Amendment (2027-01-02)

The last line under "Consequences" says enforcement of the egress rule is
behind a flag that is off by default. Since January 2027 it
is on by default (`enable_network_policy`), after three sessions with it on.
The decision here does not change.

"Stage once" in the Decision describes a run from a laptop.
[ADR-022](022-stage-weights-from-a-ci-runner.md) proposes staging from a CI
runner, one large file at a time; what the pods trust does not change.

"Shown for one model" under "Consequences" still holds. Since 2027-01-02
`kserve-vllm-s3.yaml` also has a service and a pinned manifest digest for
each of the two 7B models; they have not been staged or served this way.
