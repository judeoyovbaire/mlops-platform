# aws-platform module inputs.
#
# This module owns the Kubernetes platform layer that is common to every AWS
# environment (Karpenter pools, core Helm releases, Kyverno policies,
# monitoring stack, namespaces, storage classes). It
# was created to end a dev/prod copy-paste that once shipped prod GPU nodes
# tagged Environment: dev. The repo now runs dev only (ADR-017); environment
# differences stay explicit inputs so a second environment needs no copies.

variable "environment" {
  description = "Environment name (dev | prod) — used for tagging and labels"
  type        = string

  validation {
    condition     = contains(["dev", "prod"], var.environment)
    error_message = "environment must be dev or prod."
  }
}

variable "eks" {
  description = <<-EOT
    Outputs object of the environment's EKS module (pass `eks = module.eks`).
    Consumed attributes: cluster_name, cluster_endpoint, oidc_provider_arn,
    vpc_id, karpenter_irsa_role_arn, karpenter_node_role_name,
    karpenter_interruption_queue_name,
    aws_lb_controller_irsa_role_arn, loki/tempo IRSA role ARNs,
    loki/tempo S3 bucket ids, model_weights_irsa_role_arn, s3_cidr_blocks,
    sts_endpoint_ips.
  EOT
  type        = any
}

variable "cluster_name" {
  description = "EKS cluster name"
  type        = string
}

variable "ami_release" {
  description = "amazon-eks-ami release tag (vYYYYMMDD) for the Karpenter EC2NodeClass al2023@ alias; the same tag pins the managed node group in modules/eks."
  type        = string

  validation {
    condition     = can(regex("^v[0-9]{8}$", var.ami_release))
    error_message = "Must be an amazon-eks-ami release tag such as v20261031."
  }
}

variable "aws_region" {
  description = "AWS region"
  type        = string
}

variable "kserve_ingress_domain" {
  description = "Ingress domain for KServe inference services"
  type        = string
}

variable "slack_notifications_enabled" {
  description = "Enable Slack alert notifications"
  type        = bool
  default     = false
}

variable "slack_channel" {
  description = "Slack channel for alerts"
  type        = string
  default     = ""
}

variable "tags" {
  description = "Common resource tags"
  type        = map(string)
  default     = {}
}

variable "argocd_extra_values_files" {
  description = <<-EOT
    Extra ArgoCD Helm values files layered on top of the base values
    (absolute paths — build with abspath()/path.module in the caller).
    Empty for dev; a hook for an HA overlay if another environment returns.
  EOT
  type        = list(string)
  default     = []
}

# --- Helm chart versions (single source: helm-versions.auto.tfvars at root,
# --- passed through by the calling environment) ---

variable "helm_alloy_version" {
  description = "Grafana Alloy Helm chart version"
  type        = string
}

variable "helm_argocd_version" {
  description = "Argo CD Helm chart version"
  type        = string
}

variable "helm_aws_lb_controller_version" {
  description = "AWS Load Balancer Controller Helm chart version"
  type        = string
}

variable "helm_cert_manager_version" {
  description = "cert-manager Helm chart version"
  type        = string
}

variable "helm_dcgm_exporter_version" {
  description = "NVIDIA DCGM exporter Helm chart version"
  type        = string
}

variable "helm_external_secrets_version" {
  description = "External Secrets Operator Helm chart version"
  type        = string
}

variable "helm_karpenter_version" {
  description = "Karpenter Helm chart version"
  type        = string
}

variable "helm_keda_version" {
  description = "KEDA Helm chart version"
  type        = string
}

variable "helm_kserve_version" {
  description = "KServe (kserve-crd and kserve-resources) Helm chart version"
  type        = string
}

variable "helm_kyverno_version" {
  description = "Kyverno Helm chart version"
  type        = string
}

variable "helm_loki_version" {
  description = "Loki Helm chart version"
  type        = string
}

variable "helm_opencost_version" {
  description = "OpenCost Helm chart version"
  type        = string
}

variable "helm_otel_collector_version" {
  description = "OpenTelemetry Collector Helm chart version"
  type        = string
}

variable "helm_prometheus_stack_version" {
  description = "kube-prometheus-stack Helm chart version"
  type        = string
}

variable "helm_tempo_version" {
  description = "Tempo Helm chart version"
  type        = string
}

variable "grafana_admin_password" {
  description = "Grafana admin password (generated in the environment's secrets.tf)"
  type        = string
  sensitive   = true
}

variable "enable_grafana_cloud_remote_write" {
  description = "Ship evidence metrics to Grafana Cloud (survives cluster teardown). Requires the <cluster_name>/grafana-cloud/remote-write secret in Secrets Manager."
  type        = bool
  default     = false
}

variable "grafana_cloud_remote_write_url" {
  description = "Grafana Cloud Prometheus push endpoint (not sensitive - credentials come from Secrets Manager)"
  type        = string
  default     = ""
}

variable "helm_nvidia_device_plugin_version" {
  description = "nvidia-device-plugin chart version (exposes nvidia.com/gpu on GPU nodes)"
  type        = string
}
