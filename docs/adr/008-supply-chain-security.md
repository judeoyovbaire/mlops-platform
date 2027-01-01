# ADR-008: Supply Chain Security with Sigstore and SLSA

## Status

Accepted

## Context

Container supply chain attacks are an increasing threat. The platform builds and deploys ML pipeline images (training, pretrained model serving) to Kubernetes clusters across three clouds. Without image provenance verification, a compromised CI pipeline or registry could inject malicious images into production.

Key requirements:

- Cryptographic proof that images were built by our CI pipeline
- No static signing keys to manage or rotate
- Provenance metadata linking images to source commits
- Runtime enforcement preventing unsigned images from running
- SBOM (Software Bill of Materials) attached to every image

## Decision

We will adopt **Sigstore Cosign keyless signing** with **SLSA v1 Build Level 2 provenance** (GitHub artifact attestations) for all container images.

1. **Cosign keyless signing** via GitHub Actions OIDC — no static keys, certificates tied to workflow identity
2. **SLSA provenance** (v1, Build L2) via `actions/attest-build-provenance` on the pushed digest
3. **Signature verification in CI** by digest, against the same exact identity the cluster enforces
4. **Kyverno ClusterPolicy** enforcing signature verification at admission time
5. **SBOMs** generated with Trivy and attested to images via `cosign attest --type spdxjson`

## Consequences

### Positive

- Zero key management overhead — Sigstore keyless uses ephemeral certificates from Fulcio CA
- Cryptographic proof that images were built by GitHub Actions from this repository
- SLSA Build L2 provenance: signed, service-generated provenance tied to the exact digest (L3 would need an isolated reusable builder such as slsa-github-generator; not adopted)
- Kyverno blocks unsigned/tampered images before they reach the cluster
- SBOMs enable vulnerability scanning of deployed images
- Transparent log (Rekor) provides public audit trail

### Negative

- Requires `id-token: write` permission in GitHub Actions workflows
- Cosign verification adds latency to pod admission (~1-2s)
- External dependency on Sigstore infrastructure (Fulcio, Rekor)

### Neutral

- Kyverno policy runs in Enforce mode for `ghcr.io/judeoyovbaire/mlops-platform/*`, Audit mode for everything else
- Can be extended to verify Helm chart provenance in the future

## Alternatives Considered

### Alternative 1: Static Key Signing

**Pros:**
- Simple to understand
- No external dependency

**Cons:**
- Key management overhead (rotation, distribution, secure storage)
- Single point of failure if key is compromised
- No automatic identity binding to CI pipeline

**Why not chosen:** Keyless signing eliminates key management entirely while providing stronger identity guarantees through OIDC binding.

### Alternative 2: Notation (Microsoft/AWS)

**Pros:**
- OCI-native signing format
- AWS Signer and Azure Key Vault integration

**Cons:**
- Less mature ecosystem than Sigstore
- Cloud-specific tooling fragments multi-cloud story
- No built-in transparency log

**Why not chosen:** Sigstore is the CNCF standard with broader ecosystem support, and keyless signing is more elegant than cloud-specific key management.

## References

- [Sigstore Cosign](https://docs.sigstore.dev/cosign/signing/signing_with_containers/)
- [SLSA Framework](https://slsa.dev/)
- [Kyverno Image Verification](https://kyverno.io/docs/writing-policies/verify-images/)
- [GitHub Artifact Attestations](https://docs.github.com/en/actions/security-for-github-actions/using-artifact-attestations)

## Amendment (2026-11-01)

The original claim of SLSA Level 3 was not met: provenance was a hand-written
predicate signed by the build job itself, and `release.yaml` attested
`@sha256:latest` because the digests it referenced were never produced. The
admission policy also trusted any GitHub repository named `mlops-platform`.
Corrected in JDH-404: the Kyverno keyless attestor is pinned to
`https://github.com/judeoyovbaire/mlops-platform/.github/workflows/build-sign-publish.yaml@refs/heads/main` and `ghcr.io/judeoyovbaire/mlops-platform/*`; the build job verifies that same identity by
digest and attaches a GitHub artifact attestation (SLSA v1 Build L2).

## Amendment (2027-01-01)

From 2026-12-07 (#229, the cosign installer's new major) to this change, the
build signed images the cluster would not admit. cosign 3 stores the
signature as a Sigstore bundle attached to the image and writes no `.sig`
tag; the policy looked only for the tag. The build's `cosign verify` step
passed throughout, and the gap was found when a session's Job was refused on
2026-12-31 ([record](../evidence/session-2026-12-31/README.md), finding 1).

Two changes. The policy entry is `type: SigstoreBundle`, so it accepts any
Sigstore bundle attached to the image's digest and signed by the pinned
workflow identity: today the cosign signature, the build provenance or the
SBOM attestation. The two older images tried have only the provenance
bundle. And the verifier that decides is now the one that is tested: the
build runs the policy with the Kyverno CLI against the digest it has just
signed, before it attests provenance (first shown by the first build after
this change), and a pull request that touches the policy or the manifests
runs it against the images they pin (`scripts/test-image-admission.sh`, with
a copy of the policy that trusts another workflow as the case that must
fail). Tried on Kyverno 1.19.2 in a local cluster
([record](../evidence/kind-2027-01-01/README.md)); not yet on EKS.

What the bundle path does differently in Kyverno 1.19.2, read from its
source (`pkg/image/verifiers/cpol/cosign/sigstore.go`) and not tested one by
one: the issuer and subject are matched exactly and the bundle is bound to
the image digest, as before; a transparency-log entry is required; the trust
root comes from Sigstore's TUF repository, so the `rekor.url` in the policy
is not used; the certificate's signed certificate timestamp is not checked,
which the old path did by default; an image with only a `.sig` tag and no
bundle is refused; and a digest with more than 50 attached artifacts is
refused.

Still true and still a limit: signing, provenance and the policy all rest on
one workflow identity. Kyverno's `ClusterPolicy` is deprecated in favour of
`ImageValidatingPolicy`; that migration is JDH-414 and is not part of this.
