# The instance's IAM role — the ONLY source of AWS credentials on the box
# (golden rule 7: no static keys). Scoped to exactly the permissions in the
# AGENTS.md §11 prod env matrix: the strategy-document bucket + the SSM
# parameter prefix holding broker credentials.

data "aws_iam_policy_document" "ec2_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "quant" {
  name_prefix        = "quant-control-centre-"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume_role.json
}

data "aws_iam_policy_document" "quant" {
  # S3 — the strategy-document bucket (spec §5: one JSON doc per strategy).
  statement {
    sid       = "StrategyBucketList"
    actions   = ["s3:ListBucket"]
    resources = ["arn:aws:s3:::${var.s3_bucket}"]
  }

  statement {
    sid       = "StrategyBucketObjects"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["arn:aws:s3:::${var.s3_bucket}/*"]
  }

  # SSM Parameter Store — broker credentials under SECRETS_PREFIX.
  # SecureString decrypts via the default aws/ssm KMS key, whose key policy
  # allows SSM use — no explicit kms: permissions needed (AGENTS.md §11).
  statement {
    sid = "BrokerSecrets"
    actions = [
      "ssm:PutParameter",
      "ssm:GetParameter",
      "ssm:DeleteParameter",
      "ssm:GetParametersByPath",
      "ssm:DescribeParameters",
    ]
    resources = ["arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.secrets_prefix}/*"]
  }
}

data "aws_caller_identity" "current" {}

resource "aws_iam_role_policy" "quant" {
  name_prefix = "quant-control-centre-"
  role        = aws_iam_role.quant.id
  policy      = data.aws_iam_policy_document.quant.json
}

resource "aws_iam_instance_profile" "quant" {
  name_prefix = "quant-control-centre-"
  role        = aws_iam_role.quant.name
}
