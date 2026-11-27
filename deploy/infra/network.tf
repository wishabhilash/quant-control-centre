# Security group: Caddy (80 for the ACME challenge, 443 for the dashboard)
# plus SSH per the chosen access model. Caddy terminates TLS and provisions
# its own Let's Encrypt certificate for the nip.io hostname.

resource "aws_security_group" "quant" {
  name_prefix = "quant-control-centre-"
  description = "quant-control-centre: Caddy HTTP(S) + SSH"
  vpc_id      = data.aws_vpc.default.id

  ingress {
    description = "HTTP - ACME HTTP-01 challenge + redirect to HTTPS"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description = "HTTPS - dashboard (Caddy to uvicorn :8000)"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description = "SSH - CI deploy + operator access"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = var.allowed_ssh_cidrs
  }

  egress {
    description = "All outbound (S3, SSM, brokers, ACME)"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  lifecycle {
    create_before_destroy = true
  }
}
