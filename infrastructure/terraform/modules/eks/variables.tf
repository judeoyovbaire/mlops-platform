# EKS Module Variables

variable "cluster_name" {
  description = "Name of the EKS cluster"
  type        = string
}

variable "environment" {
  description = "Deployment environment"
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "Environment must be dev, staging, or prod."
  }
}

variable "cluster_version" {
  description = "Kubernetes version for the EKS cluster"
  type        = string
  default     = "1.37"

  validation {
    # EKS takes a minor version only; 1.31-1.33 are extended support (2026-11).
    condition     = can(regex("^1\\.3[1-7]$", var.cluster_version))
    error_message = "Cluster version must be an EKS-offered minor version, 1.31-1.37 (e.g. 1.37)."
  }
}

variable "cluster_endpoint_public_access" {
  description = "Enable public access to EKS API endpoint. Set to false for production environments with VPN/bastion access."
  type        = bool
  default     = false # Secure by default - enable only if needed
}

variable "cluster_endpoint_public_access_cidrs" {
  description = "List of CIDR blocks allowed to access the EKS public endpoint. Only used when cluster_endpoint_public_access is true. Restrict to your organization's IP ranges."
  type        = list(string)
  default     = [] # Empty by default - must be explicitly configured if public access is enabled
}

variable "vpc_cidr" {
  description = "CIDR block for the VPC"
  type        = string
  default     = "10.0.0.0/16"

  validation {
    condition     = can(cidrhost(var.vpc_cidr, 0))
    error_message = "VPC CIDR must be a valid IPv4 CIDR block (e.g., 10.0.0.0/16)."
  }
}

variable "enable_kms_encryption" {
  description = "Enable customer-managed KMS encryption for S3 and CloudWatch Logs"
  type        = bool
  default     = true
}

variable "private_subnets" {
  description = "Private subnet CIDR blocks"
  type        = list(string)
  default     = ["10.0.1.0/24", "10.0.2.0/24", "10.0.3.0/24"]
}

variable "public_subnets" {
  description = "Public subnet CIDR blocks"
  type        = list(string)
  default     = ["10.0.101.0/24", "10.0.102.0/24", "10.0.103.0/24"]
}

variable "single_nat_gateway" {
  description = "Use a single NAT gateway for cost savings"
  type        = bool
  default     = true
}

variable "enable_network_policy" {
  description = <<-EOT
    Enforce Kubernetes NetworkPolicy with the VPC CNI network policy agent, and
    create the STS interface endpoint that the S3-weights pod needs once its
    egress is restricted. On by default since January 2027 (JDH-401), after the
    platform ran healthy with it on in the sessions of 2026-12-08, 2026-12-23
    and 2026-12-31. With false, every NetworkPolicy in the baseline is synced
    and none is enforced.
  EOT
  type        = bool
  default     = true
}

variable "enable_session_image_repository" {
  description = <<-EOT
    Create a private ECR repository, <cluster name>/vllm/vllm-openai, for a
    copy of the vLLM image that lasts as long as the cluster (ADR-023). GPU
    nodes that pull from it should get the layers through the S3 gateway
    endpoint and not the NAT gateway (not measured). Off by default. The deploy role needs the ecr:
    actions from the bootstrap stack before this is turned on. The deploy
    workflow sets it from its session_image input and then fills the
    repository (scripts/copy-session-image.sh). Not yet run: the repository
    has never been created.
  EOT
  type        = bool
  default     = false
}

# General node group
variable "general_instance_types" {
  description = "Instance types for general node group"
  type        = list(string)
  default     = ["t3.large"]
}

variable "general_min_size" {
  description = "Minimum size of general node group"
  type        = number
  default     = 2
}

variable "general_max_size" {
  description = "Maximum size of general node group"
  type        = number
  default     = 5
}

variable "general_desired_size" {
  description = "Desired size of general node group"
  type        = number
  default     = 2
}

variable "ami_release" {
  description = "amazon-eks-ami release tag (vYYYYMMDD) for the managed node group. Resolved to the AMI release_version through the per-image SSM parameters, so it boots the same release as Karpenter's al2023@ alias."
  type        = string

  validation {
    condition     = can(regex("^v[0-9]{8}$", var.ami_release))
    error_message = "Must be an amazon-eks-ami release tag such as v20261031."
  }
}

# Cluster access
variable "cluster_admin_arns" {
  description = "List of IAM ARNs to grant cluster admin access"
  type        = list(string)
  default     = []
}

variable "enable_cluster_creator_admin_permissions" {
  description = "Enable cluster admin permissions for the identity that creates the cluster"
  type        = bool
  default     = true
}

# VPC Flow Logs
variable "enable_vpc_flow_logs" {
  description = "Enable VPC Flow Logs for network troubleshooting"
  type        = bool
  default     = true
}

variable "flow_logs_retention_days" {
  description = "Number of days to retain VPC Flow Logs in CloudWatch"
  type        = number
  default     = 30

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.flow_logs_retention_days)
    error_message = "Flow logs retention days must be a valid CloudWatch Logs retention value."
  }
}

# Tags
variable "tags" {
  description = "Tags to apply to all resources"
  type        = map(string)
  default = {
    project    = "mlops-platform"
    managed_by = "terraform"
  }
}

variable "availability_zone_suffixes" {
  description = "Availability Zone letters the VPC spans, appended to the region name (eu-west-1 + a = eu-west-1a). Changing this replaces subnets."
  type        = list(string)
  default     = ["a", "b", "c"]

  validation {
    condition     = length(var.availability_zone_suffixes) >= 2 && alltrue([for s in var.availability_zone_suffixes : can(regex("^[a-z]$", s))])
    error_message = "Give at least two single-letter Availability Zone suffixes (EKS needs subnets in two AZs)."
  }
}
