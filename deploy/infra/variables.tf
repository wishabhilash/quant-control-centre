variable "aws_region" {
  description = "AWS region. Must match the S3 bucket region (AGENTS.md §11 prod env matrix)."
  type        = string
  default     = "ap-south-1"
}

variable "existing_eip_ip" {
  description = "Public IP of an EXISTING Elastic IP to reuse (e.g. the running instance's). Leave empty to allocate a new one. Reusing keeps the nip.io hostname and the EC2_HOST GitHub secret stable across the migration."
  type        = string
  default     = ""
}

variable "instance_type" {
  description = "EC2 instance type for the control centre. ARM types (t4g.*) are supported — broker SDKs and the scientific stack all publish aarch64 wheels (verified 2026-11)."
  type        = string
  default     = "t4g.small"
}

variable "key_pair_name" {
  description = "Name of an EXISTING EC2 key pair for SSH access (create one in the console/CLI first)."
  type        = string
}

variable "allowed_ssh_cidrs" {
  description = "CIDR ranges allowed to reach port 22. Restrict this to your own IP — do not ship 0.0.0.0/0 to production."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "s3_bucket" {
  description = "Strategy-document bucket (S3_BUCKET in the prod env matrix, §11). Default: the bucket the current production instance uses."
  type        = string
  default     = "quant-platform-prod"
}

variable "secrets_prefix" {
  description = "SSM Parameter Store prefix holding broker credentials as SecureString (SECRETS_PREFIX, §11)."
  type        = string
  default     = "quant-control-centre/brokers"
}

variable "root_volume_size" {
  description = "GiB for the root volume (platform code, pyenv, platform venv)."
  type        = number
  default     = 20
}

variable "strategies_volume_size" {
  description = "GiB for the dedicated strategies data volume, mounted at STRATEGIES_DIR (§11)."
  type        = number
  default     = 20
}

variable "caddy_image" {
  description = "Caddy container image (podman, Quadlet-managed). Pin the tag — never use :latest on a host serving TLS."
  type        = string
  default     = "docker.io/library/caddy:2.8.4"
}

variable "redis_image" {
  description = "Redis container image for the tick bus (podman, Quadlet-managed)."
  type        = string
  default     = "docker.io/library/redis:8-alpine"
}
