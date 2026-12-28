terraform {
  # Conservative floor; the root stacks require >= 1.11 (S3 native locking)
  # and are what actually bounds the version in use.
  required_version = ">= 1.8"

  # Constraints mirror environments/aws/*/providers.tf. The helm bound matters:
  # this module uses the helm provider 3.x syntax (`set = [...]` lists, and
  # `kubernetes = {}` in the root provider), which 2.x cannot parse. Keep
  # `~> 3.3` in step with the root providers.tf.
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 3.4"
    }
    helm = {
      source  = "hashicorp/helm"
      version = "~> 3.3"
    }
    kubectl = {
      # alekc/kubectl: maintained fork of gavinbunney/kubectl (no release
      # since 2025-01). 3.x is the plugin-framework rewrite; kubectl_manifest
      # keeps the 2.x client-side drift detection by default. lazy_load stays
      # set (root providers.tf): 2.3+ failed at configure on an unknown host
      # without it, and that has not been retested on 3.x.
      source  = "alekc/kubectl"
      version = "~> 3.0"
    }
    null = {
      source  = "hashicorp/null"
      version = "~> 3.2"
    }
  }
}
