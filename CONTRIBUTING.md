# Contributing

This is a single-maintainer repository. Changes go through pull requests that must pass the required CI checks.

## Prerequisites

- Python 3.12 (`.python-version`)
- [uv](https://docs.astral.sh/uv/)
- Terraform 1.17 (CI pins the exact patch release in `TERRAFORM_VERSION`, `.github/workflows/ci-cd.yaml`; the root stacks need `>= 1.11` for S3 native state locking, the modules `>= 1.8`)
- kubectl, Helm 3, AWS CLI v2, Docker

## Setup

```bash
git clone https://github.com/judeoyovbaire/mlops-platform.git
cd mlops-platform
uv sync                          # installs the dev dependency group
uv run pre-commit install
make validate && make test
```

## Checks

```bash
uv run ruff check scripts/ tests/
uv run ruff format --check scripts/ tests/
uv run mypy scripts/
terraform fmt -check -recursive infrastructure/terraform/
```

`uv run pre-commit run --all-files` runs the same hooks CI runs (job `pre-commit`). The kubeconform hook runs `scripts/validate-manifests.sh` and needs the binary on PATH (`brew install kubeconform`); the Terraform validate/tflint/docs hooks need their tools and are skipped in that job (job `validate-terraform` runs validate and tflint) (`SKIP=terraform_validate,terraform_tflint,terraform_docs,pytest-check,no-commit-to-branch`).

## Tests

| Type | Location | Command |
|------|----------|---------|
| Unit | `tests/unit/` | `uv run pytest tests/unit` |
| Kyverno policies | `tests/policies/` | `scripts/test-policies.sh` |

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/): `<type>(<scope>): <description>`, with types `feat`, `fix`, `docs`, `refactor`, `test`, `chore`.

```
feat(karpenter): restrict GPU pool to g5 (vLLM crashes on T4)
```

## Documentation layout

```
docs/
├── architecture.md   # System design
├── adr/              # Architecture Decision Records
├── runbooks/         # Operational procedures
├── retros/           # Deployment retrospectives
└── evidence/         # Captured run evidence
```

For a significant architectural decision, copy `docs/adr/template.md` to `docs/adr/NNN-title.md` and add it to `docs/adr/README.md`.
