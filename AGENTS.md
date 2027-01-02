# AGENTS.md

Instructions for AI coding agents working in this repository. People should
start with [README.md](README.md) and [CONTRIBUTING.md](CONTRIBUTING.md); this
file repeats only what an agent needs before it changes anything.

## What this is

An LLM inference platform on AWS EKS: Terraform builds the cluster and
installs the controllers, ArgoCD syncs the policy and monitoring baseline, and
vLLM runs on KServe on a Karpenter GPU spot pool. The cluster exists only
during short, paid sessions on one AWS account and is torn down the same day.
The design is in [docs/architecture.md](docs/architecture.md), the decisions
in [docs/adr/](docs/adr/README.md).

## Do not touch the cloud

Nothing here needs a live cluster to be changed, tested or reviewed.

- Do not run `terraform apply` or `terraform destroy`, the Makefile targets
  that wrap them (`make deploy`, `make deploy-aws`, `make destroy`,
  `make destroy-aws`, `make terraform-apply`, `make terraform-destroy` and
  their `-aws` forms), `scripts/deploy-aws.sh`, `scripts/destroy-aws.sh`, or
  `gh workflow run`, and do not apply the bootstrap stack
  (`infrastructure/terraform/bootstrap/`), unless the maintainer asks for
  that exact action in this conversation. A deploy creates a cluster that
  bills by the hour.
- Do not run `kubectl` or `aws` commands that change anything. Read-only
  calls are fine when the maintainer has a session open.
- A session follows
  [docs/runbooks/burst-session.md](docs/runbooks/burst-session.md), from the
  capacity check to the teardown sweep. Do not shorten it.

## Setup and checks

Python 3.12 with [uv](https://docs.astral.sh/uv/); Terraform 1.17 (CI pins the
patch release in `.github/workflows/ci-cd.yaml`).

```bash
uv sync                                   # dev dependencies
uv run pytest tests/unit                  # unit tests, a few seconds, no network
uv run scripts/test-policies.sh           # Kyverno policy tests (needs the kyverno CLI)
scripts/test-image-admission.sh           # the signature policy against the pinned images (kyverno CLI, network)
uv run scripts/test-alert-rules.sh        # alert rule tests (promtool, or docker or podman)
uv run ruff check scripts/ tests/
uv run ruff format --check scripts/ tests/
uv run mypy scripts/
terraform fmt -check -recursive infrastructure/terraform/
# the hooks the CI pre-commit job runs (needs kubeconform on PATH):
SKIP=terraform_validate,terraform_tflint,terraform_docs,pytest-check,no-commit-to-branch \
  uv run pre-commit run --all-files
```

The two test scripts need PyYAML, which `uv run` provides. Some pre-commit
hooks rewrite files (ruff, markdownlint); look at what they changed before
staging it. CI also runs `terraform validate` and tflint (job "Validate
Terraform"). `make validate` does the first locally, but it initialises
the dev stack directory with `-backend=false`: that directory then needs
`terraform init -reconfigure` with the backend before anything reads or
destroys real state (runbook, "Teardown").

Run the unit tests after every change, including a change to documentation or
a manifest: many of them check that manifests, Terraform, scripts and the
runbook agree with each other. If one fails, fix the disagreement; do not
relax the test.

Without the `SKIP` list, `terraform_docs` rewrites module READMEs; leave
that out of the change.

Three files are generated, and a unit test fails if they drift: edit
`scripts/dashboards/llm_serving_board.py`, not
`infrastructure/kubernetes/dashboards/gpu-dashboard.yaml`, and
`scripts/benchmark/results_chart.py` and
`scripts/benchmark/autoscaling_chart.py`, not the two charts in
`examples/llm-inference/results/`.

## Layout

| Path | What is there |
|---|---|
| `infrastructure/terraform/modules/eks` | VPC, cluster, node group, IAM roles for service accounts, the weights bucket |
| `infrastructure/terraform/modules/aws-platform` | Everything installed into the cluster: Karpenter pools, KServe, KEDA, Kyverno, monitoring. The five pod-rule policies, the registry allow-list among them, are in `kyverno.tf` |
| `infrastructure/terraform/environments/aws/dev` | The stack a session deploys; component versions are pinned here and in `infrastructure/terraform/helm-versions.auto.tfvars` |
| `infrastructure/terraform/bootstrap/aws` | State bucket and the GitHub Actions deploy role; applied by hand |
| `infrastructure/kubernetes` | What ArgoCD syncs: the other Kyverno policies (`governance/`), NetworkPolicies, quotas, alert rules, dashboards |
| `infrastructure/helm` | Values files for the charts Terraform installs |
| `examples/llm-inference` | The vLLM InferenceServices, autoscaling, benchmark Jobs, and the results |
| `scripts` | Benchmark harness, weight staging and verification, capacity check, deploy and teardown |
| `tests/unit`, `tests/policies`, `tests/alerts` | pytest, Kyverno CLI tests, promtool tests |
| `docs/evidence` | One directory per session: what was captured, and a README that says what it shows. `kind-2027-01-01` is a local check and `bootstrap-2027-01-02` the apply of the bootstrap stack; neither is a session. Two loose files are from the July 2026 rollback demonstration |

## Rules for changes

- **Pull requests only.** `main` takes no direct push and needs the CI checks
  to pass; merges are squashed. Branch first. Commit or push only when the
  maintainer asks.
- **Conventional Commits**: `<type>(<scope>): <description>`, with `feat`,
  `fix`, `docs`, `refactor`, `test` or `chore`.
- **Versions are pinned and Renovate bumps them.** Do not bump a chart, an
  image or an AMI by hand alongside another change. Images are referenced by
  an immutable tag or a digest, never `:latest`, and only from the registries
  the Kyverno allow-list admits.
- **A new or changed Kyverno policy needs a case in `tests/policies`**, and a
  new or changed alert rule a case in `tests/alerts`. Policies live in two
  places (see Layout), and `scripts/test-policies.sh` expects exactly the
  five it names in `kyverno.tf`.
- **A significant design decision gets an ADR**: copy
  `docs/adr/template.md` and add it to `docs/adr/README.md`.
- **Keep least privilege.** Pods get AWS access through IAM roles for service
  accounts, CI through OIDC; there are no static AWS credentials and none may
  be added. A new permission is listed in
  [docs/irsa-access-matrix.md](docs/irsa-access-matrix.md).
- **No secrets in the repository or in output.** The vLLM API key and the
  Grafana password are created per session; never print, log or commit them.
  `make secrets`, `make secrets-aws` and `make port-forward-argocd` print
  credentials: do not run them.
  `detect-secrets` runs in pre-commit against `.secrets.baseline`.

## Rules for claims

This repository is read as evidence, so what the documentation says must be
true and checkable.

- Every number, date and "this ran" statement traces to a file under
  `docs/evidence/`, `examples/llm-inference/results/` or `docs/retros/`. If there is no
  capture, say that it was read and not saved, or that it is inferred.
- Say what has not been shown as plainly as what has. `docs/architecture.md`
  keeps a list of what has run on a cluster and what has not; keep it current
  when a session changes it.
- Evidence captures are records. Do not edit a capture to tidy it. If a
  session's README has to be corrected, the correction says that it is one.
- Do not add an account id, an ARN, a credential or a personal detail to a
  new file. Nothing from an employer or a client belongs here.
