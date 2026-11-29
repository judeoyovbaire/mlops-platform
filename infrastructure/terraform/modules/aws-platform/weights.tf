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
