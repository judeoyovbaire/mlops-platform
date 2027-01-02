# S3 Storage for MLOps Platform
# Buckets for Loki logs and Tempo traces

# S3 bucket for Loki logs storage
resource "aws_s3_bucket" "loki_logs" {
  bucket = "${var.cluster_name}-loki-logs-${data.aws_caller_identity.current.account_id}"

  # Non-prod teardown empties versioned buckets automatically - the July
  # destroy stalled on BucketNotEmpty until object versions were purged by
  # hand (docs/retros/aws-deploy-retro-2026-07.md, finding group 7).
  force_destroy = var.environment != "prod"

  tags = var.tags
}

resource "aws_s3_bucket_versioning" "loki_logs" {
  bucket = aws_s3_bucket.loki_logs.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "loki_logs" {
  bucket = aws_s3_bucket.loki_logs.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = var.enable_kms_encryption ? "aws:kms" : "AES256"
      kms_master_key_id = var.enable_kms_encryption ? aws_kms_key.mlops[0].arn : null
    }
    bucket_key_enabled = var.enable_kms_encryption
  }
}

resource "aws_s3_bucket_public_access_block" "loki_logs" {
  bucket = aws_s3_bucket.loki_logs.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# Lifecycle policy for Loki logs (retain for 30 days)
resource "aws_s3_bucket_lifecycle_configuration" "loki_logs" {
  bucket = aws_s3_bucket.loki_logs.id

  rule {
    id     = "delete-old-logs"
    status = "Enabled"

    expiration {
      days = 30
    }

    noncurrent_version_expiration {
      noncurrent_days = 7
    }
  }
}

# S3 bucket for Tempo traces storage
resource "aws_s3_bucket" "tempo_traces" {
  bucket = "${var.cluster_name}-tempo-traces-${data.aws_caller_identity.current.account_id}"

  # Non-prod teardown empties versioned buckets automatically - the July
  # destroy stalled on BucketNotEmpty until object versions were purged by
  # hand (docs/retros/aws-deploy-retro-2026-07.md, finding group 7).
  force_destroy = var.environment != "prod"

  tags = var.tags
}

resource "aws_s3_bucket_versioning" "tempo_traces" {
  bucket = aws_s3_bucket.tempo_traces.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "tempo_traces" {
  bucket = aws_s3_bucket.tempo_traces.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = var.enable_kms_encryption ? "aws:kms" : "AES256"
      kms_master_key_id = var.enable_kms_encryption ? aws_kms_key.mlops[0].arn : null
    }
    bucket_key_enabled = var.enable_kms_encryption
  }
}

resource "aws_s3_bucket_public_access_block" "tempo_traces" {
  bucket = aws_s3_bucket.tempo_traces.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# Lifecycle policy for Tempo traces (retain for 7 days)
resource "aws_s3_bucket_lifecycle_configuration" "tempo_traces" {
  bucket = aws_s3_bucket.tempo_traces.id

  rule {
    id     = "delete-old-traces"
    status = "Enabled"

    expiration {
      days = 7
    }

    noncurrent_version_expiration {
      noncurrent_days = 3
    }
  }
}

# S3 bucket for staged model weights (JDH-401)
#
# One prefix per model revision, models/<name>/<hf revision>/, holding the
# files of that revision and a manifest.json with the SHA-256 of each
# (scripts/weights/stage_weights.py). Serving pods read it through a
# read-only role and verify every file against a manifest digest pinned in
# git (scripts/weights/fetch_weights.py), so write access to this bucket is
# not enough to change what a GPU loads.
#
# The bucket lives and dies with the dev cluster, like the others here:
# weights are staged again at the start of a session.
resource "aws_s3_bucket" "model_weights" {
  #checkov:skip=CKV_AWS_18:Access logging needs a second bucket; a same-day dev cluster does not keep one. Object reads are verified by digest in the pod.
  #checkov:skip=CKV_AWS_144:No cross-region replication: the content is reproducible from the pinned Hub revision.
  #checkov:skip=CKV2_AWS_62:No event notifications: nothing consumes them.
  bucket = "${var.cluster_name}-model-weights-${data.aws_caller_identity.current.account_id}"

  force_destroy = var.environment != "prod"

  tags = var.tags
}

resource "aws_s3_bucket_versioning" "model_weights" {
  bucket = aws_s3_bucket.model_weights.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "model_weights" {
  bucket = aws_s3_bucket.model_weights.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = var.enable_kms_encryption ? "aws:kms" : "AES256"
      kms_master_key_id = var.enable_kms_encryption ? aws_kms_key.mlops[0].arn : null
    }
    bucket_key_enabled = var.enable_kms_encryption
  }
}

resource "aws_s3_bucket_public_access_block" "model_weights" {
  bucket = aws_s3_bucket.model_weights.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# A replaced object keeps its old version for a week (enough to see what was
# overwritten), and an upload that never finished does not stay billed.
resource "aws_s3_bucket_lifecycle_configuration" "model_weights" {
  bucket = aws_s3_bucket.model_weights.id

  rule {
    id     = "expire-replaced-and-unfinished"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 7
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

# ECR repository for a session copy of the vLLM image (ADR-023)
#
# Off by default, and not yet run. Every new GPU node pulls the vLLM image
# from Docker Hub through the NAT gateway, which bills each GiB. ECR keeps
# image layers in S3, so a pull from a repository in this region should bring
# them through the S3 gateway endpoint (endpoints.tf) instead: that follows
# from the route table and is not measured. The Karpenter node
# role can already read ECR (karpenter.tf).
#
# The repository lives and dies with the cluster, like the buckets above: the
# deploy copies the image into it, by digest, at the start of a session
# (scripts/copy-session-image.sh, from the deploy workflow's session_image
# input; written, not yet run). No lifecycle
# policy: it exists for hours. Tags are immutable, so what a tag names cannot
# be replaced during the session.
resource "aws_ecr_repository" "vllm" {
  #checkov:skip=CKV_AWS_136:A byte-for-byte copy of a public image, deleted the same day; a customer key adds a grant and a failure mode and protects nothing.
  count = var.enable_session_image_repository ? 1 : 0

  name                 = "${var.cluster_name}/vllm/vllm-openai"
  image_tag_mutability = "IMMUTABLE"

  # Non-prod teardown deletes the repository with its images, as it empties
  # the buckets above.
  force_delete = var.environment != "prod"

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }

  tags = var.tags
}
