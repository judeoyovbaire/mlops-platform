# IAM Roles and Policies for MLOps Platform
# IRSA (IAM Roles for Service Accounts) for EKS workloads

# IRSA for EBS CSI Driver
module "ebs_csi_irsa" {
  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts"
  version = "6.11.3"

  name                  = "${var.cluster_name}-ebs-csi"
  attach_ebs_csi_policy = true

  oidc_providers = {
    main = {
      provider_arn               = module.eks.oidc_provider_arn
      namespace_service_accounts = ["kube-system:ebs-csi-controller-sa"]
    }
  }

  tags = var.tags
}

# IRSA for AWS Load Balancer Controller
module "aws_lb_controller_irsa" {
  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts"
  version = "6.11.3"

  name                                   = "${var.cluster_name}-aws-lb-controller"
  attach_load_balancer_controller_policy = true

  oidc_providers = {
    main = {
      provider_arn               = module.eks.oidc_provider_arn
      namespace_service_accounts = ["kube-system:aws-load-balancer-controller"]
    }
  }

  tags = var.tags
}

# IRSA for Loki S3 access
module "loki_irsa" {
  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts"
  version = "6.11.3"

  name = "${var.cluster_name}-loki"

  oidc_providers = {
    main = {
      provider_arn               = module.eks.oidc_provider_arn
      namespace_service_accounts = ["monitoring:loki"]
    }
  }

  policies = {
    loki_s3 = aws_iam_policy.loki_s3.arn
  }

  tags = var.tags
}

# S3 policy for Loki
resource "aws_iam_policy" "loki_s3" {
  name        = "${var.cluster_name}-loki-s3"
  description = "Policy for Loki to access S3 logs bucket"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:DeleteObject",
          "s3:ListBucket"
        ]
        Resource = [
          aws_s3_bucket.loki_logs.arn,
          "${aws_s3_bucket.loki_logs.arn}/*"
        ]
      },
      {
        # Buckets are SSE-KMS encrypted and the key policy delegates to
        # IAM, so S3 reads/writes also need the data-key operations.
        # ViaService keeps the grant usable only through S3. Standing rule:
        # docs/irsa-access-matrix.md - S3 access always ships with this.
        Effect = "Allow"
        Action = [
          "kms:GenerateDataKey",
          "kms:Decrypt"
        ]
        Resource = "*"
        Condition = {
          StringEquals = {
            "kms:ViaService" = "s3.${data.aws_region.current.region}.amazonaws.com"
          }
        }
      }
    ]
  })
}

# IRSA for Tempo S3 access
module "tempo_irsa" {
  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts"
  version = "6.11.3"

  name = "${var.cluster_name}-tempo"

  oidc_providers = {
    main = {
      provider_arn               = module.eks.oidc_provider_arn
      namespace_service_accounts = ["monitoring:tempo"]
    }
  }

  policies = {
    tempo_s3 = aws_iam_policy.tempo_s3.arn
  }

  tags = var.tags
}

# S3 policy for Tempo
resource "aws_iam_policy" "tempo_s3" {
  name        = "${var.cluster_name}-tempo-s3"
  description = "Policy for Tempo to access S3 traces bucket"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:DeleteObject",
          "s3:ListBucket"
        ]
        Resource = [
          aws_s3_bucket.tempo_traces.arn,
          "${aws_s3_bucket.tempo_traces.arn}/*"
        ]
      },
      {
        # Buckets are SSE-KMS encrypted and the key policy delegates to
        # IAM, so S3 reads/writes also need the data-key operations.
        # ViaService keeps the grant usable only through S3. Standing rule:
        # docs/irsa-access-matrix.md - S3 access always ships with this.
        Effect = "Allow"
        Action = [
          "kms:GenerateDataKey",
          "kms:Decrypt"
        ]
        Resource = "*"
        Condition = {
          StringEquals = {
            "kms:ViaService" = "s3.${data.aws_region.current.region}.amazonaws.com"
          }
        }
      }
    ]
  })
}

# IRSA for serving pods that read staged model weights (JDH-401)
#
# Read-only, and only for the ServiceAccount mlops:vllm-weights. Nothing in
# the cluster can write the bucket: staging is done from outside
# (scripts/weights/stage_weights.py).
module "model_weights_irsa" {
  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts"
  version = "6.11.3"

  name = "${var.cluster_name}-model-weights"

  oidc_providers = {
    main = {
      provider_arn               = module.eks.oidc_provider_arn
      namespace_service_accounts = ["mlops:vllm-weights"]
    }
  }

  policies = {
    model_weights_read = aws_iam_policy.model_weights_read.arn
  }

  tags = var.tags
}

resource "aws_iam_policy" "model_weights_read" {
  name        = "${var.cluster_name}-model-weights-read"
  description = "Read-only access to staged model weights for serving pods"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid      = "ReadStagedWeights"
          Effect   = "Allow"
          Action   = ["s3:GetObject"]
          Resource = "${aws_s3_bucket.model_weights.arn}/models/*"
        },
        {
          # Not needed to read an object. With it a missing key answers 404
          # instead of 403, which is the difference between "not staged" and
          # "not allowed" when a pod fails to start.
          Sid      = "ListStagedWeights"
          Effect   = "Allow"
          Action   = ["s3:ListBucket"]
          Resource = aws_s3_bucket.model_weights.arn
          Condition = {
            StringLike = {
              "s3:prefix" = "models/*"
            }
          }
        },
      ],
      # The bucket is SSE-KMS encrypted and the key policy delegates to IAM,
      # so a read also needs Decrypt (docs/irsa-access-matrix.md). This key
      # only, and only through S3.
      var.enable_kms_encryption ? [
        {
          Sid      = "DecryptStagedWeights"
          Effect   = "Allow"
          Action   = ["kms:Decrypt"]
          Resource = aws_kms_key.mlops[0].arn
          Condition = {
            StringEquals = {
              "kms:ViaService" = "s3.${data.aws_region.current.region}.amazonaws.com"
            }
          }
        },
      ] : []
    )
  })
}
