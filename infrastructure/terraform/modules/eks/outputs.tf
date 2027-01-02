# EKS Module Outputs

output "cluster_name" {
  description = "Name of the EKS cluster"
  value       = module.eks.cluster_name
}

output "cluster_endpoint" {
  description = "Endpoint for the EKS cluster API server"
  value       = module.eks.cluster_endpoint
}

output "cluster_certificate_authority_data" {
  description = "Base64 encoded certificate data for the cluster"
  value       = module.eks.cluster_certificate_authority_data
  sensitive   = true
}

output "oidc_provider_arn" {
  description = "ARN of the OIDC provider for the cluster"
  value       = module.eks.oidc_provider_arn
}

output "cluster_security_group_id" {
  description = "Security group ID attached to the EKS cluster"
  value       = module.eks.cluster_security_group_id
}

output "node_security_group_id" {
  description = "Security group ID attached to the EKS nodes"
  value       = module.eks.node_security_group_id
}

# VPC outputs
output "vpc_id" {
  description = "ID of the VPC"
  value       = module.vpc.vpc_id
}

output "private_subnets" {
  description = "List of private subnet IDs"
  value       = module.vpc.private_subnets
}

output "public_subnets" {
  description = "List of public subnet IDs"
  value       = module.vpc.public_subnets
}

output "s3_cidr_blocks" {
  description = "S3 address ranges of the region, from the gateway endpoint"
  value       = aws_vpc_endpoint.s3.cidr_blocks
}

output "sts_endpoint_ips" {
  description = "Private addresses of the STS interface endpoint; empty without NetworkPolicy enforcement"
  value       = data.aws_network_interface.sts_endpoint[*].private_ip
}

# Observability storage outputs
output "loki_s3_bucket" {
  description = "S3 bucket for Loki logs"
  value       = aws_s3_bucket.loki_logs.id
}

output "tempo_s3_bucket" {
  description = "S3 bucket for Tempo traces"
  value       = aws_s3_bucket.tempo_traces.id
}

output "loki_irsa_role_arn" {
  description = "IAM role ARN for Loki IRSA"
  value       = module.loki_irsa.arn
}

output "tempo_irsa_role_arn" {
  description = "IAM role ARN for Tempo IRSA"
  value       = module.tempo_irsa.arn
}

# Staged model weights
output "model_weights_s3_bucket" {
  description = "S3 bucket for staged model weights (models/<name>/<hf revision>/)"
  value       = aws_s3_bucket.model_weights.id
}

output "model_weights_irsa_role_arn" {
  description = "IAM role ARN for the read-only weights ServiceAccount (mlops:vllm-weights)"
  value       = module.model_weights_irsa.arn
}

# Session copy of the vLLM image (ADR-023)
output "session_image_repository_url" {
  description = "URL of the session ECR repository for the vLLM image; null unless enable_session_image_repository is set"
  # Written out from values known at plan, not read from the resource: the
  # Kyverno allow-list is built from it (modules/aws-platform/kyverno.tf), and
  # a policy body that is unknown until apply is something the one-pass local
  # deploy has never been run with. It is the form ECR gives repository_url in
  # the aws partition, the only one this stack is deployed in.
  value = var.enable_session_image_repository ? "${data.aws_caller_identity.current.account_id}.dkr.ecr.${data.aws_region.current.region}.amazonaws.com/${aws_ecr_repository.vllm[0].name}" : null
}

# Kubeconfig command
output "configure_kubectl" {
  description = "Command to configure kubectl"
  value       = "aws eks update-kubeconfig --region ${data.aws_region.current.region} --name ${module.eks.cluster_name}"
}

# Karpenter outputs
output "karpenter_irsa_role_arn" {
  description = "IAM role ARN for Karpenter IRSA"
  value       = module.karpenter_irsa.arn
}

output "nvidia_ami_release_version" {
  description = "Release version of the NVIDIA AL2023 node image for the pinned ami_release. Read at plan so a release without an NVIDIA variant fails before any GPU node is needed."
  value       = data.aws_ssm_parameter.al2023_nvidia_release.insecure_value
}

output "karpenter_node_role_name" {
  description = "IAM role name for Karpenter nodes"
  value       = aws_iam_role.karpenter_node.name
}

output "karpenter_node_instance_profile_name" {
  description = "Instance profile name for Karpenter nodes"
  value       = aws_iam_instance_profile.karpenter_node.name
}

output "karpenter_interruption_queue_name" {
  description = "SQS queue Karpenter drains for spot interruption, rebalance and health events (settings.interruptionQueue)"
  value       = aws_sqs_queue.karpenter_interruption.name
}

# Access Information
output "access_info" {
  description = "Access information for deployed services"
  value       = <<-EOT
    ============================================================
    EKS Cluster Access Information
    ============================================================

    Cluster Name: ${module.eks.cluster_name}
    Region: ${data.aws_region.current.region}
    Kubernetes Version: ${var.cluster_version}

    Configure kubectl:
      aws eks update-kubeconfig --region ${data.aws_region.current.region} --name ${module.eks.cluster_name}

    Service URLs (after port-forwarding):
      ArgoCD:         http://localhost:8080
      Grafana:        http://localhost:3000
  EOT
}
