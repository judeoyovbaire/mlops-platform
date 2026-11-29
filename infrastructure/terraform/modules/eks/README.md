# EKS Module

Provisions an AWS EKS cluster with VPC, one managed node group (general), S3 buckets for Loki, Tempo and staged model weights, IRSA roles, Karpenter support, and VPC Flow Logs.

There is no GPU node group: GPU serving uses the Karpenter g5 pool defined in `modules/aws-platform/karpenter.tf`.

The managed node group is pinned to the amazon-eks-ami release in `ami_release` (resolved to a `release_version` through AWS's per-image SSM parameters), the same tag Karpenter's `al2023@` alias uses, so both node paths boot one AMI release. The pin lives in `environments/aws/dev/variables.tf` (`eks_ami_release`) and Renovate tracks it.

## Usage

```hcl
module "eks" {
  source = "../../../modules/eks" # from environments/aws/dev

  ami_release = var.eks_ami_release # amazon-eks-ami tag, e.g. "v20261031"

  cluster_name    = "mlops-platform-dev"
  environment     = "dev"
  cluster_version = "1.37"
  vpc_cidr        = "10.0.0.0/16"

  tags = {
    Project    = "mlops-platform"
    managed_by = "terraform"
  }
}
```

## Inputs

| Name | Description | Type | Default | Required |
|------|-------------|------|---------|----------|
| cluster_name | Name of the EKS cluster | `string` | n/a | yes |
| environment | Deployment environment | `string` | `"dev"` | no |
| cluster_version | Kubernetes version for the EKS cluster | `string` | `"1.37"` | no |
| ami_release | amazon-eks-ami release tag (vYYYYMMDD) for the managed node group | `string` | n/a | yes |
| cluster_endpoint_public_access | Enable public access to EKS API endpoint | `bool` | `false` | no |
| cluster_endpoint_public_access_cidrs | List of CIDR blocks allowed to access the EKS public endpoint | `list(string)` | `[]` | no |
| vpc_cidr | CIDR block for the VPC | `string` | `"10.0.0.0/16"` | no |
| enable_kms_encryption | Enable customer-managed KMS encryption for S3 and CloudWatch Logs | `bool` | `true` | no |
| private_subnets | Private subnet CIDR blocks | `list(string)` | `["10.0.1.0/24", "10.0.2.0/24", "10.0.3.0/24"]` | no |
| public_subnets | Public subnet CIDR blocks | `list(string)` | `["10.0.101.0/24", "10.0.102.0/24", "10.0.103.0/24"]` | no |
| single_nat_gateway | Use a single NAT gateway for cost savings | `bool` | `true` | no |
| general_instance_types | Instance types for general node group | `list(string)` | `["t3.large"]` | no |
| general_min_size | Minimum size of general node group | `number` | `2` | no |
| general_max_size | Maximum size of general node group | `number` | `5` | no |
| general_desired_size | Desired size of general node group | `number` | `2` | no |
| cluster_admin_arns | List of IAM ARNs to grant cluster admin access | `list(string)` | `[]` | no |
| enable_cluster_creator_admin_permissions | Enable cluster admin permissions for the cluster creator | `bool` | `true` | no |
| enable_vpc_flow_logs | Enable VPC Flow Logs for network troubleshooting | `bool` | `true` | no |
| flow_logs_retention_days | Number of days to retain VPC Flow Logs in CloudWatch | `number` | `30` | no |
| tags | Tags to apply to all resources | `map(string)` | `{ project = "mlops-platform", managed_by = "terraform" }` | no |

## Outputs

| Name | Description |
|------|-------------|
| cluster_name | Name of the EKS cluster |
| cluster_endpoint | Endpoint for the EKS cluster API server |
| cluster_certificate_authority_data | Base64 encoded certificate data for the cluster |
| oidc_provider_arn | ARN of the OIDC provider for the cluster |
| cluster_security_group_id | Security group ID attached to the EKS cluster |
| node_security_group_id | Security group ID attached to the EKS nodes |
| vpc_id | ID of the VPC |
| private_subnets | List of private subnet IDs |
| public_subnets | List of public subnet IDs |
| loki_s3_bucket | S3 bucket for Loki logs |
| tempo_s3_bucket | S3 bucket for Tempo traces |
| loki_irsa_role_arn | IAM role ARN for Loki IRSA |
| tempo_irsa_role_arn | IAM role ARN for Tempo IRSA |
| model_weights_s3_bucket | S3 bucket for staged model weights (`models/<name>/<hf revision>/`) |
| model_weights_irsa_role_arn | IAM role ARN for the read-only weights ServiceAccount (`mlops:vllm-weights`) |
| aws_lb_controller_irsa_role_arn | IAM role ARN for AWS Load Balancer Controller IRSA |
| configure_kubectl | Command to configure kubectl |
| karpenter_irsa_role_arn | IAM role ARN for Karpenter IRSA |
| nvidia_ami_release_version | Release version of the NVIDIA AL2023 node image for the pinned ami_release; read at plan as a guard |
| karpenter_node_role_name | IAM role name for Karpenter nodes |
| karpenter_node_instance_profile_name | Instance profile name for Karpenter nodes |
| access_info | Access information for deployed services |
