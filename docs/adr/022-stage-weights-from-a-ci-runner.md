# ADR-022: Stage model weights from a CI runner

## Status

Proposed. Written 2027-01-02. The workflow, the script mode and the deploy
role's statements are in the repository; none of them has run against a
bucket.

## Context

[ADR-019](019-weights-from-s3-against-a-pinned-manifest.md) serves weights
from S3 against a manifest digest pinned in git. The bucket is created by a
session's deploy and destroyed by its teardown, so the weights are staged
again in every session, and that step ran from a laptop: 18 min 23 s of
upload for the 3.1 GB of the 1.5B model on 2026-12-23, over a phone hotspot,
after a 3 GB upload had timed out on 2026-12-08 (those sessions' records).

The two 7B models, 15.24 GB and 5.58 GB (the Hub's file sizes for the two
pinned revisions, read on 2027-01-02 and not saved), still download from the
Hugging Face Hub at every pod start. Those bytes cross the NAT gateway, whose data charge
was larger than the GPU nodes in all three sessions that have a bill by
usage type ([findings, section 6](../../examples/llm-inference/results/FINDINGS.md#6-what-a-session-costs-beyond-the-gpu)).
Serving them from S3 takes them off the gateway only if staging does not put
them back on it.

## Decision

1. **A runner stages, not a laptop and not the cluster.**
   `.github/workflows/stage-weights.yaml` runs `stage_weights.py` on a
   GitHub-hosted runner. The bytes go from the Hub to the runner to S3;
   transfer into S3 is not charged and does not pass the cluster's NAT
   gateway. The requests and the storage are charged, in cents.
2. **Its own workflow, dispatched by hand when stage 1 of the deploy is
   green.** The deploy workflow's concurrency group is shared with push runs
   on `main`, and the deploy is one job. A separate workflow has its own
   groups (one for staging, one for checking pins), can run beside stage 2,
   and can be rerun alone.
3. **The pin decides.** Each model is a row in the workflow's matrix: name,
   Hub repository, revision and manifest digest, equal to what the
   InferenceService pins (a unit test compares them). A `verify-pins` job
   with no AWS access recomputes each digest from the Hub first; `stage`
   passes the pin as `--expect-manifest-sha256`, so nothing is uploaded for
   a revision whose manifest is not the pinned one.
4. **One large file on disk at a time.** `--stream` downloads, checks,
   uploads and deletes the large files in turn, because the disk GitHub
   publishes for a standard runner (14 GB, its figure, not measured here)
   is smaller than the bf16 model. Every file is still
   compared with what the Hub publishes for the commit before it is
   uploaded, and the manifest is still uploaded last.
5. **The deploy role may write the weights.** It could already put objects
   in project buckets but not use the session's key. It gets
   `kms:GenerateDataKey` and `kms:Decrypt` on project-tagged keys, only
   through S3 and only for a weights bucket (the encryption context), and
   `s3:AbortMultipartUpload` under `models/` of a weights bucket. The
   conditions narrow this grant. They are not a boundary: the role creates
   and administers those keys, so it could grant itself more.
6. **Dependencies are locked by hash**
   (`scripts/weights/requirements-stage.txt`), as the image's are.

## Consequences

### Positive

- Staging no longer depends on the laptop's uplink or on the proxy client
  being off.
- The pods' trust does not move: they verify every object against the
  digest in git, so a runner, or anyone else who can write the bucket,
  cannot change what a GPU loads.
- A pin can be checked without AWS credentials: by anyone with the one
  command in the example's README, or by someone with write access
  dispatching `verify-pins` on a branch.

### Negative

- CI gains write access to the bucket the GPUs read and use of its key.
  What bounds it is the pod's verification, not the role.
- The deploy role's trust policy admits runs on `main`, pull requests from
  branches of this repository, and any job that names a GitHub environment
  of it, whatever the environment is called. Since 2027-01-02 the `dev` and
  `production` environments are restricted to the `main` branch (a
  repository setting, read back from the GitHub API that day; it is not in
  the repository), so a job can name one of those two only from `main`.
  When this was first written they had no rules. That restriction does not
  close the path: the policy accepts any environment name, GitHub creates
  an environment the first time a job names a new one (its documentation,
  not tried here), and a `pull_request` job from a branch of this
  repository can assume the role as well. So someone with write access can
  still reach the role with a workflow changed on a branch. That was true
  before this change; what is new is that the role can write the weights
  bucket and use its key. The trust policy has since been changed to name
  the one environment the workflows use, `dev`, which closes the first
  route once the bootstrap stack is applied; the pull request route
  remains.
- `--stream` has two differences from a full staging, stated in the
  script: files staged before a refusal stay in the bucket without a
  manifest, and a resumed run does not hash a large object that is already
  in the bucket.
- A third copy of each pin (the workflow matrix) beside the annotation and
  the init container's argument. A test keeps them equal.

### Not shown

- The workflow has not run. Its duration, the runner's disk use and the
  Hub-to-runner and runner-to-S3 rates are unmeasured.
- The KMS statement's encryption-context condition has not met a real
  multipart upload. If staging is denied, it is the first thing to check.
- All three models are in the matrix since 2027-01-02: the 1.5B one and the
  two 7B ones, whose S3 services and pins were added to
  `kserve-vllm-s3.yaml` that day. None has been staged from a runner, and
  the 7B models have never been staged at all or served from S3.
- No saving is claimed. The vLLM image still crosses the NAT gateway on
  every new GPU node.

## Alternatives Considered

### A job inside the deploy workflow

Rejected: it would share the `main` concurrency group with push runs, could
only start after both stages, and could not be rerun without a deploy.

### A Job in the cluster

Rejected: the download would cross the NAT gateway, which is the charge
this is meant to avoid.

### Keep staging from the laptop

Rejected as the main path. At the one rate measured (the 2026-12-23 upload
over a phone hotspot) the 7B pair would take about two hours to upload, by
arithmetic, before its download. It stays as the fallback, with CloudShell.

### A larger runner

Rejected: a paid runner to avoid a loop over files.

### A bucket that outlives the session

Rejected: staging from a runner costs cents, so persistence would save
minutes and give up the claim that nothing is left between sessions.

## References

- [ADR-019](019-weights-from-s3-against-a-pinned-manifest.md)
- `.github/workflows/stage-weights.yaml`, `scripts/weights/stage_weights.py`
- [Session record, 2026-12-31](../evidence/session-2026-12-31/README.md),
  "Addition, 2027-01-02: cost"
- [`docs/irsa-access-matrix.md`](../irsa-access-matrix.md), the
  `mlops-platform-github-actions` row
