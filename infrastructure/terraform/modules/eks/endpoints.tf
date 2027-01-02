# VPC endpoints

# S3 gateway endpoint. Free, and it keeps S3 traffic from the private subnets
# off the NAT gateway: Loki and Tempo writes, image layers pulled from ECR
# (which serves them from S3), and the model weights staged in S3 (JDH-401).
# Its cidr_blocks attribute is the list of S3 ranges for the region, which the
# egress NetworkPolicy of the S3-weights pod allows (modules/aws-platform,
# weights.tf).
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = module.vpc.vpc_id
  service_name      = "com.amazonaws.${data.aws_region.current.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = module.vpc.private_route_table_ids

  tags = merge(var.tags, { Name = "${var.cluster_name}-s3" })
}

# STS interface endpoint, only with NetworkPolicy enforcement (the default). A pod that may
# reach S3 and nothing else still has to exchange its IRSA token at the
# regional STS endpoint, and STS publishes no address ranges to allow. With
# private DNS the regional name resolves to these interfaces for the whole
# VPC, so the policy can name their addresses. About 0.011 USD per hour and
# interface while the cluster is up.
resource "aws_security_group" "sts_endpoint" {
  count = var.enable_network_policy ? 1 : 0

  name        = "${var.cluster_name}-sts-endpoint"
  description = "HTTPS from the VPC to the STS interface endpoint"
  vpc_id      = module.vpc.vpc_id

  ingress {
    description = "HTTPS from the VPC"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }

  tags = merge(var.tags, { Name = "${var.cluster_name}-sts-endpoint" })
}

resource "aws_vpc_endpoint" "sts" {
  count = var.enable_network_policy ? 1 : 0

  vpc_id              = module.vpc.vpc_id
  service_name        = "com.amazonaws.${data.aws_region.current.region}.sts"
  vpc_endpoint_type   = "Interface"
  subnet_ids          = module.vpc.private_subnets
  security_group_ids  = [aws_security_group.sts_endpoint[0].id]
  private_dns_enabled = true

  tags = merge(var.tags, { Name = "${var.cluster_name}-sts" })
}

# One interface per private subnet. The ids are known only after the endpoint
# exists, so these are read during apply.
data "aws_network_interface" "sts_endpoint" {
  count = var.enable_network_policy ? length(var.private_subnets) : 0

  id = tolist(aws_vpc_endpoint.sts[0].network_interface_ids)[count.index]
}
