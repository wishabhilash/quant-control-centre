# The EC2 instance, its dedicated strategies volume, and the Elastic IP.
#
# The Elastic IP drives the nip.io hostname baked into the Caddyfile.
# Two modes (var.existing_eip_ip):
#   - set  → look up the existing EIP (e.g. the one the current instance uses);
#            migration keeps the same hostname and CI secrets. Associating it
#            with the new instance detaches it from the old one.
#   - empty → allocate a fresh EIP (standalone, so its address is known before
#            the launch template is rendered).
data "aws_eip" "existing" {
  count     = var.existing_eip_ip == "" ? 0 : 1
  public_ip = var.existing_eip_ip
}

resource "aws_eip" "new" {
  count  = var.existing_eip_ip == "" ? 1 : 0
  domain = "vpc"
}

locals {
  eip_allocation_id = var.existing_eip_ip == "" ? aws_eip.new[0].allocation_id : data.aws_eip.existing[0].id
  eip_public_ip     = var.existing_eip_ip == "" ? aws_eip.new[0].public_ip : data.aws_eip.existing[0].public_ip
}

resource "aws_launch_template" "quant" {
  name_prefix   = "quant-control-centre-"
  description   = "Quant Strategy Control Centre host (AGENTS.md sec 11 prod layout)"
  image_id      = data.aws_ami.ubuntu.id
  instance_type = var.instance_type
  key_name      = var.key_pair_name

  block_device_mappings {
    device_name = "/dev/sda1"

    ebs {
      volume_size           = var.root_volume_size
      volume_type           = "gp3"
      delete_on_termination = true
      encrypted             = true
    }
  }

  # Dedicated data volume for strategies (STRATEGIES_DIR, §11) — kept outside
  # the platform code tree; the platform reconstructs it from S3 after loss.
  block_device_mappings {
    device_name = "/dev/sdf"

    ebs {
      volume_size           = var.strategies_volume_size
      volume_type           = "gp3"
      delete_on_termination = true
      encrypted             = true
    }
  }

  metadata_options {
    http_tokens = "required" # IMDSv2 only
  }

  iam_instance_profile {
    name = aws_iam_instance_profile.quant.name
  }

  network_interfaces {
    subnet_id                   = sort(data.aws_subnets.default.ids)[0]
    security_groups             = [aws_security_group.quant.id]
    associate_public_ip_address = true
  }

  user_data = base64encode(templatefile("${path.module}/templates/userdata.sh.tftpl", {
    strategies_dir   = "/var/lib/quant-control-centre/strategies"
    dashboard_domain = "${local.eip_public_ip}.nip.io"
    backend_port     = 8000
    caddy_image      = var.caddy_image
    redis_image      = var.redis_image
  }))

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_instance" "quant" {
  launch_template {
    id      = aws_launch_template.quant.id
    version = "$Latest"
  }

  tags = {
    Name = "quant-control-centre"
  }
}

resource "aws_eip_association" "quant" {
  instance_id   = aws_instance.quant.id
  allocation_id = local.eip_allocation_id
}
