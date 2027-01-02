# ADR-023: A session copy of the vLLM image in ECR

## Status

Proposed (2027-01-02). Written and not run. The repository (off by
default), the admission entry for it, the deploy workflow's `session_image`
input and the step that copies the image are in the repository. The
deploy-role permissions are in the bootstrap stack, which was applied by hand
on 2027-01-02 ([record](../evidence/bootstrap-2027-01-02/README.md)); no
deploy has used them.
See "Not shown".

## Context

The cluster exists for a few hours at a time and its nodes sit in private
subnets. Every new GPU node pulls the vLLM image (`vllm/vllm-openai`, from
Docker Hub) through the NAT gateway, which bills each GiB that crosses it.

- The NAT gateway's data charge was the largest line of the bill in all three
  GPU sessions that have a breakdown: 3.28 USD on 2026-11-29, 2.44 USD on
  2026-12-23 and 2.75 USD (57.3 GB) on 2026-12-31, more than the GPU nodes
  each time
  ([findings, section 6](../../examples/llm-inference/results/FINDINGS.md)).
  The rate billed was 0.048 USD per GiB.
- On 2026-12-31 the gateway's byte counts were saved in 5-minute steps
  ([session record, "Addition, 2027-01-02: cost"](../evidence/session-2026-12-31/README.md)).
  By inference from their timing, the third GPU node pulled 9.68 GB
  (9.01 GiB) before it could serve, most of it the vLLM image: about
  0.43 USD for one node. No capture lists what was fetched, so this is an
  inferred figure, and one node was costed, not three.
- That is paid again for every node a deploy or a scale-out adds, because a
  new node has an empty image cache.

The VPC has an S3 gateway endpoint, which is free
(`infrastructure/terraform/modules/eks/endpoints.tf`). ECR keeps image layers
in S3, and a pull takes the manifest from ECR and the layers from S3 (AWS's
ECR documentation). So a pull from a private ECR repository in the region
should bring the layers through that endpoint and not the NAT gateway,
leaving only the authorisation and manifest requests to cross the gateway.
That follows from the route table; it has not been measured here.
The Karpenter node role already has `AmazonEC2ContainerRegistryReadOnly`
(`modules/eks/karpenter.tf`).

The weights have the same problem and their own answer
([ADR-019](019-weights-from-s3-against-a-pinned-manifest.md)). This record is
about the image.

## Decision

1. **A repository that exists only for the session.** Terraform creates
   `<cluster name>/vllm/vllm-openai` in ECR with the cluster and deletes it,
   images included, with the cluster (`force_delete` outside prod). It is in
   `modules/eks/storage.tf`, behind `enable_session_image_repository`.
2. **Off by default, behind a Terraform variable.** A deploy that does not
   set it creates nothing and admits nothing new. The deploy workflow sets
   it from its `session_image` input, which is unticked unless asked for.
   With it ticked, a preflight asks ECR, before anything is created, for a
   login token and for that repository by name. A role without the
   permissions is expected to be refused there (not tried); the create and
   the push cannot be checked that way.
3. **Filled by a CI runner, by digest.** The deploy copies the `linux/amd64`
   image from Docker Hub with skopeo, addressed by digest, so the digest in
   ECR equals Docker Hub's. The runner is outside the VPC, so the copy does
   not cross the NAT gateway.
4. **The manifests keep the Docker Hub reference.** The examples still say
   `vllm/vllm-openai:<tag>`, which is what Renovate bumps and what works with
   the repository off. The runbook rewrites the image when it applies them.
5. **The allow-list admits exactly that repository.**
   `restrict-image-registries` gains two entries when the repository exists,
   the repository URL followed by `:*` and by `@sha256:*`, and none
   otherwise. It is not an ECR registry wildcard: the earlier
   `*.amazonaws.com/*` was removed because it admitted any registry whose
   path contained the rest.
6. **Tags are immutable and images are scanned on push.** Encryption is
   AES256, not a customer key: the content is a copy of a public image, and
   a key adds a grant and a way to fail for nothing it protects.
7. **No lifecycle policy.** The repository lives for hours.

## Consequences

### Positive

- If the inference above holds, a new GPU node would no longer pay for the
  image in NAT data. This is the expected effect, not a measured one.
- Nothing is left between sessions, as with the buckets.
- The admission rule still names what may run: one repository, by its full
  URL. `tests/policies/session-registry` holds the cases, among them another
  repository in the same registry, the same path in another account or
  region, and a repository whose name only begins with this one, all
  refused.
- With the variable off the platform is as it was: the policy Terraform
  applies is the same text as before, and `tests/policies/pod-rules` still
  refuses an ECR image.

### Negative

- While the variable's default is false, neither Checkov nor Trivy looks at
  the repository in CI: a resource with a count of zero is not evaluated
  (tried in a scratch copy, not saved). Its immutable tags, scan on push
  and the reason for the Checkov skip are held only by a unit test until
  the default changes.

- vLLM is not signature-verified, from Docker Hub or from ECR:
  `verify-image-signatures` covers this repository's own images only. The
  integrity claim for the copy is that its digest equals Docker Hub's, which
  holds only if the copy is made by digest and the pod is then run by that
  digest or by an immutable tag.
- A copy that fails leaves the repository empty. The session then falls back
  to the Docker Hub reference and pays the data charge as before.
- A teardown that fails can leave the repository behind, and ECR bills
  storage for it until it is deleted. `scripts/destroy-aws.sh` looks for it
  in its verification and the runbook's sweep counts repositories; neither
  has run.
- The image that runs differs from the committed manifest in its registry.
  The runbook says so, and asks a session to record which reference ran.
- The deploy role gets `ecr:` actions (one repository path per cluster and
  the registry login), a wider role for a saving of cents per node.
- The pattern `<url>:*` is a text match. Its `*` also takes `/` and `:`, so
  it admits strings such as `<url>:5000/other:v1`. That is not a valid image
  reference and names no other registry, and the policy test records it.

### Neutral

- The copy is `scripts/copy-session-image.sh`, run by the deploy job between
  its two Terraform stages. It skips the copy when the tag is already there
  with the same digest, stops when it is there with another, and refuses an
  example manifest whose vLLM image line is not in the plain form it and the
  runbook's `sed` rewrite. Its failure does not fail the deploy.
- The deploy-role permissions are in the bootstrap stack and the access
  matrix; the stack is applied by hand.
- `scripts/test-policies.sh` renders the Terraform policies twice, with the
  entry empty and with it filled for a fixture repository.
- Only `linux/amd64` is copied; the GPU pool has no other architecture.

## Not shown

Nothing here has run.

- The repository has not been created on any account.
- No image has been copied, and no digest in ECR has been compared with
  Docker Hub's.
- No node has pulled from ECR, so the path through the S3 gateway endpoint
  has not been measured and no saving is claimed.
- The allow-list entry has been run with the Kyverno CLI against a fixture
  URL only, not at admission on a cluster.
- The copy script has run against stub commands only. skopeo has not been
  run by it, so that ECR keeps the manifest's digest, and that the copy
  fits in its 15 minutes, are not shown.
- The role has its `ecr:` actions since the bootstrap stack was applied on
  2027-01-02, by IAM's policy simulation. No deploy has run with the input
  ticked, so the preflight, the create and the push have not met them.

## Alternatives Considered

### Alternative 1: ECR interface endpoints

**Pros:**
- The authorisation and manifest requests would stay off the NAT gateway too.

**Cons:**
- An interface endpoint is billed by the hour for each interface, about
  0.011 USD (the figure `endpoints.tf` gives for the STS endpoint), and ECR
  needs two services across the zones.
- What they would carry is kilobytes; the layers already go through S3.

**Why not chosen:** it costs more than it saves. It also does nothing about
Docker Hub, which is where the image comes from today.

### Alternative 2: An ECR pull-through cache

**Pros:**
- No copy step: the first pull fills the cache.

**Cons:**
- For Docker Hub it needs a Docker Hub credential stored in Secrets Manager.
- The first pull of each session still goes upstream.

**Why not chosen:** it needs a long-lived Docker Hub token stored in the
account. The repository's rule is about static AWS credentials, and this is
the same kind of thing for another service.

### Alternative 3: A repository that persists between sessions

**Pros:**
- No copy on each deploy.

**Cons:**
- Storage is billed all month for a few hours of use.
- It belongs to no cluster, so it needs its own stack and its own cleanup.

**Why not chosen:** it gives up "nothing is left between sessions".

### Alternative 4: A node image with vLLM baked in

**Pros:**
- No pull at all, so the node also serves sooner.

**Cons:**
- A persistent artefact, rebuilt on every AMI bump and every vLLM bump.
- The pinned EKS NVIDIA image would be replaced by one built here.

**Why not chosen:** a build pipeline and a stored image for a session
platform.

### Alternative 5: A containerd mirror on the nodes

**Pros:**
- The manifests would not change at all.

**Cons:**
- The pod says Docker Hub and the node pulls from somewhere else.

**Why not chosen:** the admission policy would then describe something the
node does not do.

### Alternative 6: A Kyverno mutate policy that rewrites the image

**Pros:**
- No rewrite step in the runbook.

**Cons:**
- A sixth Terraform policy, and one that changes what was applied.

**Why not chosen:** the applied manifest would differ from what runs without
anyone having written the difference down.

## References

- [FINDINGS, section 6](../../examples/llm-inference/results/FINDINGS.md):
  what a session costs beyond the GPU
- [Session 2026-12-31](../evidence/session-2026-12-31/README.md), "Addition,
  2027-01-02: cost": the bill by usage type and the gateway's byte counts
- `infrastructure/terraform/modules/eks/storage.tf`,
  `infrastructure/terraform/modules/aws-platform/kyverno.tf`,
  `tests/policies/session-registry/`
- [ADR-019](019-weights-from-s3-against-a-pinned-manifest.md): the same
  problem for the weights
