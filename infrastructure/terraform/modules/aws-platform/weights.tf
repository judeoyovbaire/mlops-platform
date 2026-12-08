# ServiceAccount for serving pods that load staged weights from S3 (JDH-401)
#
# The only identity in the cluster that can read the weights bucket, and it
# can only read (modules/eks/iam.tf, model_weights_irsa). A vLLM pod that
# names it runs the weights-fetch init container, which downloads one model
# revision and verifies it against a manifest digest pinned in git
# (scripts/weights/fetch_weights.py, examples/llm-inference).
resource "kubernetes_service_account_v1" "vllm_weights" {
  metadata {
    name      = "vllm-weights"
    namespace = kubernetes_namespace_v1.mlops.metadata[0].name
    labels = {
      "app.kubernetes.io/part-of" = "mlops-platform"
    }
    annotations = {
      "eks.amazonaws.com/role-arn" = var.eks.model_weights_irsa_role_arn
    }
  }

  # The pod only needs the projected token IRSA mounts, not an API token.
  automount_service_account_token = false
}

# Egress of the pods that load staged weights: S3 and STS, nothing else
# (JDH-401). NetworkPolicy has no host names, so "no Hugging Face Hub" is said
# as "only these addresses": the S3 ranges of the region and the STS endpoint
# interfaces, where the init container exchanges its IRSA token. DNS comes
# from default-deny-egress in the baseline (infrastructure/kubernetes/
# network-policies.yaml), which no longer allows 443 to everywhere.
#
# In Terraform, not in the baseline, because the addresses are only known
# here. Inert until var.enable_network_policy is on in modules/eks; the STS
# rule exists only then, because an egress rule with an empty "to" would
# allow every destination.
locals {
  weights_egress_s3 = {
    to    = [for cidr in var.eks.s3_cidr_blocks : { ipBlock = { cidr = cidr } }]
    ports = [{ protocol = "TCP", port = 443 }]
  }
  weights_egress_sts = {
    to    = [for ip in var.eks.sts_endpoint_ips : { ipBlock = { cidr = "${ip}/32" } }]
    ports = [{ protocol = "TCP", port = 443 }]
  }
}

resource "kubectl_manifest" "allow_weights_from_s3" {
  yaml_body = yamlencode({
    apiVersion = "networking.k8s.io/v1"
    kind       = "NetworkPolicy"
    metadata = {
      name      = "allow-weights-from-s3"
      namespace = kubernetes_namespace_v1.mlops.metadata[0].name
      labels = {
        "app.kubernetes.io/part-of" = "mlops-platform"
      }
    }
    spec = {
      podSelector = {
        matchLabels = {
          "mlops.io/weights-source" = "s3"
        }
      }
      policyTypes = ["Egress"]
      egress = concat(
        [local.weights_egress_s3],
        length(var.eks.sts_endpoint_ips) > 0 ? [local.weights_egress_sts] : [],
      )
    }
  })

  lifecycle {
    precondition {
      condition     = length(var.eks.s3_cidr_blocks) > 0
      error_message = "The S3 gateway endpoint returned no address ranges: the rule would have an empty peer list, which allows every destination."
    }
  }
}
