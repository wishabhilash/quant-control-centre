# Terraform + provider pins, and the remote state backend.
#
# State is stored in S3, with locking done BY S3 itself (a conditional-write
# lock object next to the state file — no DynamoDB table). Requires Terraform
# >= 1.10. The backend block is empty here because `backend` does not accept
# variables — supply the values at init time:
#
#   terraform init -backend-config=backend.hcl
#
# See backend.hcl.example and README.md (one-time state-bucket bootstrap).

terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }

  backend "s3" {}
}

provider "aws" {
  region = var.aws_region

  # No static keys — the operator's own AWS identity (SSO/profile/env) is used
  # for Terraform, exactly as the instance uses its IAM role (golden rule 7).
}
