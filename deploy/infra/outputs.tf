output "elastic_ip" {
  description = "Public IP of the instance (the existing EIP if var.existing_eip_ip was set, otherwise newly allocated)."
  value       = local.eip_public_ip
}

output "dashboard_domain" {
  description = "nip.io hostname Caddy serves (and provisions a Let's Encrypt certificate for)."
  value       = "${local.eip_public_ip}.nip.io"
}

output "ssh_command" {
  description = "SSH entry point (key must match var.key_pair_name)."
  value       = "ssh ubuntu@${local.eip_public_ip}"
}

output "next_step" {
  description = "What to run after terraform apply."
  value       = "Update the EC2_HOST + EC2_KNOWN_HOSTS GitHub secrets, then run the ci-deploy workflow (workflow_dispatch) to install the platform."
}
