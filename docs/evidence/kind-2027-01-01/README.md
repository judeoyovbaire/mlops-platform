# Local check, 2027-01-01: the signature policy against Sigstore bundles

Not a session: no AWS resource was created. A kind cluster on a laptop
(podman) with the Kyverno chart the platform pins, 3.9.2, which runs Kyverno
1.19.2, and the Kyverno CLI at the same version. Times are UTC.

It answers one question left by the 2026-12-31 session
([finding 1](../session-2026-12-31/README.md)): the cluster refused
`llm-bench:f7be71f` with "no signatures found". Is the fix on the signing
side or the policy side, and does the fix still check who signed?

## What was found

- **The signing side cannot go back.** The build of `d60bff8` used cosign
  3.1.5 (read from the log of build run 53052104107; not saved), and that
  of `f7be71f` is taken to have, since it left the same kind of artifacts.
  Its `cosign sign` has no option for the old format (its documented flags
  were read; not saved). In the registry (`referrers.txt`) each of the three
  images built since #229 has three cosign signature bundles, one per tag
  signed, a provenance bundle and an SBOM attestation bundle, attached as
  OCI referrers, and no `sha256-<digest>.sig` tag. The two older images have
  the `.sig` tag and one bundle, the provenance.
- **One line in the policy reads the bundles.** `type: SigstoreBundle` on
  the `verifyImages` entry, with the attestor unchanged.

## What was run

`admission-kind.txt`: the policy applied to the cluster with its cache off,
then server-side dry-run Pods in `mlops` for five images. `bd714ef` and
`730ba66` were built before the cosign change, the other three after.

| Case | `bd714ef` | `f7be71f` | `llm-bench:d60bff8` | `weights-fetch:730ba66` | `weights-fetch:d60bff8` |
|---|---|---|---|---|---|
| 1, the policy on `main` at `a095935` | admitted | refused | refused | admitted | refused |
| 2, with `type: SigstoreBundle` | admitted | admitted | admitted | admitted | admitted |
| 3, case 2 trusting another workflow of this repository | refused | refused | refused | refused | refused |
| 4, case 2 trusting another OIDC issuer | refused | refused | refused | refused | refused |

Case 1 reproduces the session's refusal, with the same message. Its first
`bd714ef` line ended in a DNS timeout on the laptop and is repeated at the
end of the file, where it is admitted.

`admission-cli.txt`: `scripts/test-image-admission.sh`, which runs the same
policy file with the Kyverno CLI against the registry. It admits the two
images the manifests pin, the newest build of each and `bd714ef`, and
refuses each of them under a copy of the policy that trusts another
workflow. On the policy from `main` it exits 1, naming `f7be71f`. With no
route to the registry it exits 1 as well: a network failure is reported as
a refusal of the image, never as a pass.

## What this does and does not show

- With the new line, an image is admitted when any Sigstore bundle attached
  to its digest is signed by this repository's `build-sign-publish` workflow
  on `main`: the cosign signature, the provenance or the SBOM attestation.
  For `bd714ef` and `730ba66`, which have no cosign bundle
  (`referrers.txt`), it can only be the provenance. Which bundle satisfied
  the rule is inferred from what is attached and from Kyverno's source; it
  is not printed.
- A `.sig` tag alone no longer admits an image. No such image was tried:
  both older ones also have a bundle.
- The signer is still checked: cases 3 and 4.
- Not shown: the policy on the EKS cluster, synced by ArgoCD. The fields
  Kyverno added to the live object in kind were the ones it added before
  (read and not saved), so no new ArgoCD difference is expected, but that
  has not been seen. No image signed by someone else under this repository's
  path exists to try; cases 3 and 4 stand in for it.
- The captures are as saved, except that the local work directory is
  written `<workdir>`, a temporary directory `<tmp>`, and the repository's
  hooks trimmed trailing whitespace. `admission-cli.txt` was taken again
  after the script's negative check was tightened in review.
